"""The shadow spot check after the gate, the refusal log and the gate's time-out count: off by
default; a calibration job's check is queued only once its verdict is final, runs at the lowest
priority on the kept fork, is dropped after a day's wait, never runs twice for a digest and
survives a restart; the four codes' refusals are logged from Watt's trace and status."""

from __future__ import annotations

import json
import random
import tempfile
import threading
import unittest
from typing import Any

from cadmind_einstein.archive import Archive
from cadmind_einstein.daemon import parser
from cadmind_einstein.desk import Desk
from cadmind_einstein.platform import PlatformError
from cadmind_einstein.scoring import Ledger
from cadmind_einstein.shadow import (
    KEEP_MS,
    NS_REFUSALS,
    NS_RUNS,
    WAIT_MAX_MS,
    Shadow,
    language_of,
    musts_of,
    spot_budget,
    trace_refusals,
)
from cadmind_einstein.store import Store
from tests.test_einstein import GOOD, OWNER, A, B, C, Clock, FakePlatform, wait_state
from tests.test_einstein_durable import Rig

CAL = {"set": "s1", "id": "hook"}
MUSTS = [{"id": f"m{i}", "level": "must"} for i in range(9)] + [{"id": "w", "level": "should"}]
R_UNREAD = {"code": "W0848", "requirement": "m1", "feature": "hook.tip"}
R_FITTED = {"code": "W0275", "requirement": "m2", "param": "gap", "reason": "on_reading"}
R_OTHER = {"code": "W0810", "requirement": "m3"}
EXEMPT = {"code": "W0276", "requirement": "m4", "feature": "hook.rib", "reason": "decision"}
SPOT = {"ended": "done", "grades": {"blind": 1}, "musts": {"m1": {"verdict": "covered"}}}


def trace(*lines: dict[str, Any]) -> str:
    return "\n".join(json.dumps({"type": "cli", "command": "test", **x}) for x in lines)


class SpotPlatform(FakePlatform):
    """A platform whose Watt takes ``test`` with ``spot``."""

    def __init__(self) -> None:
        super().__init__()
        self.spots: list[tuple[str, dict[str, Any]]] = []
        self.answer: Any = None
        """what a spot run answers: a dict, an exception to raise, or None for a clean result"""
        self.seen: list[Any] = []
        self.on_spot: Any = None

    def run(self, ws: str, command: str, args: Any = None, **kw: Any) -> dict[str, Any]:
        if command == "test" and "spot" in (args or {}):
            self.spots.append((ws, dict(args)))
            if self.on_spot is not None:
                self.on_spot(ws)
            if isinstance(self.answer, Exception):
                raise self.answer
            if callable(self.answer):
                return dict(self.answer(kw))
            if self.answer is not None:
                return dict(self.answer)
            return {
                "state": "done",
                "ok": True,
                "run": "spot-1",
                "compute_ms": 4200,
                "data": {
                    "guard_spot": SPOT,
                    "dependence": {
                        "limits": [{"requirement": "m2", "grade": "own", "limit": 3.2}],
                        "refusals": [],
                        "exemptions": [EXEMPT],
                        "narrowed": [{"feature": "hook:hook.rib", "requirement": "m4"}],
                    },
                },
            }
        return super().run(ws, command, args, **kw)

    def attach(self, run: str, **_: Any) -> dict[str, Any]:
        self.seen.append(("attach", run))
        return {"state": "done", "ok": True, "run": run, "data": {"guard_spot": SPOT}}


class TestSpotFacts(unittest.TestCase):
    def test_the_allowance_is_120_s_a_must_within_300_and_3600(self) -> None:
        self.assertEqual(
            [spot_budget(n) for n in (0, 1, 2, 3, 9, 30, 31, 400)],
            [0.0, 300.0, 300.0, 360.0, 1080.0, 3600.0, 3600.0, 3600.0],
        )

    def test_a_status_says_the_language_and_the_musts(self) -> None:
        self.assertEqual(language_of("0.32"), (0, 32))
        self.assertEqual(language_of("0.9"), (0, 9))
        self.assertLess(language_of("0.9"), (0, 32))  # type: ignore[operator]
        self.assertIsNone(language_of(""))
        self.assertIsNone(language_of("next"))
        self.assertEqual(musts_of({"requirements": MUSTS}), 9)
        self.assertEqual(musts_of({}), 0)

    def test_the_trace_lists_each_refusal_once_with_its_runs(self) -> None:
        text = trace(
            {"ts": "t1", "digest_after": "d1", "refusals": [R_UNREAD, R_OTHER]},
            {"ts": "t2", "digest_after": "d2", "refusals": [R_UNREAD, R_FITTED]},
            {"ts": "t3", "digest_after": "d3", "exemptions": [EXEMPT]},
        )
        rows = trace_refusals((text + "\nnot json\n").encode())
        by = {(r["code"], r["exempt"]): r for r in rows}
        self.assertEqual(set(by), {("W0848", False), ("W0275", False), ("W0276", True)})
        unread = by[("W0848", False)]
        self.assertEqual((unread["runs"], unread["first_ts"], unread["last_ts"]), (2, "t1", "t2"))
        self.assertEqual((unread["requirement"], unread["feature"]), ("m1", "hook.tip"))
        self.assertEqual(unread["digest"], "d2")


class Base(unittest.TestCase):
    shadow_spot = True
    platform: Any = SpotPlatform

    def setUp(self) -> None:
        self.p = self.platform()
        self.clock = Clock()
        self.ledger = Ledger(hour_ms=3_600_000)
        self.reg = [A, B, C]
        self.archive = Archive(None)
        self.lines: list[str] = []
        self.desk = Desk(
            self.p,
            self.ledger,
            registered=lambda: self.reg,
            clock=self.clock,
            rng=random.Random(7),  # noqa: S311 -- a test's seed
            archive=self.archive,
            log=self.lines.append,
            shadow_spot=self.shadow_spot,
        )
        for hk in (A, B, C):
            self.desk.agent_key(hk)
            self.desk.miners[hk].admitted = True

    def tearDown(self) -> None:
        self.desk.stop()

    def tick(self) -> None:
        self.desk.tick()
        self.assertTrue(self.desk.wait_idle())

    def submit(
        self,
        job: str,
        *,
        calibration: bool = True,
        deliverable: bool = True,
        language: str = "0.32",
        musts: list[dict[str, Any]] | None = None,
        extra: dict[str, Any] | None = None,
        files: dict[str, str] | None = None,
    ) -> str:
        """A job worked and submitted; its judgement is waited for. Answers the miner's
        workspace."""
        self.desk.work(A), self.desk.work(B), self.desk.work(C)
        body: dict[str, Any] = {"job": job, "brief": "A wall hook."}
        if calibration:
            body["calibration"] = CAL
        self.p.queue.append(body)
        self.tick()
        hk, w = next((h, x) for h in (A, B, C) if (x := self.desk.work(h))["job"] == job)
        self.desk.accept(hk, job)
        ws = w["workspace"]
        self.p.work(ws, {**GOOD, **(files or {})}, deliverable=deliverable)
        status = {"language": language, "requirements": MUSTS if musts is None else musts}
        self.p.ws[ws]["status_extra"] = {**status, **(extra or {})}
        self.desk.submit(hk, job, ws, "d")
        wait_state(self.desk, job, ("done",))
        self.assertTrue(self.desk.wait_idle())
        return ws

    def row(self, job: str) -> dict[str, Any]:
        assert self.desk.shadow is not None
        rows = self.desk.shadow.rows(job)
        self.assertEqual(len(rows), 1)
        return rows[0]


class TestFlagOff(Base):
    shadow_spot = False

    def test_without_the_flag_nothing_is_queued_run_or_kept(self) -> None:
        self.submit("c1")
        self.tick()
        self.tick()
        self.assertIsNone(self.desk.shadow)
        self.assertEqual(self.p.spots, [])
        self.assertEqual(self.desk.jobs["c1"].result["label"], "delivered")
        self.assertEqual([r for r in self.archive.records("c1") if r["kind"] == "shadow-spot"], [])
        self.assertFalse(any("shadow" in line for line in self.lines))

    def test_the_flag_is_off_by_default(self) -> None:
        desk = Desk(self.p, Ledger(hour_ms=3_600_000), registered=lambda: self.reg)
        self.addCleanup(desk.stop)
        self.assertIsNone(desk.shadow)
        flag = parser()._option_string_actions["--shadow-spot"]
        self.assertEqual((flag.default, flag.const), (False, True))


class TestShadowRun(Base):
    def test_a_calibration_delivery_gets_one_spot_run_after_its_verdict(self) -> None:
        states: list[tuple[str, bool]] = []
        self.p.on_spot = lambda _ws: states.append(
            (self.desk.jobs["c1"].state, "c1" in self.p.completed)
        )
        self.submit("c1")
        job = self.desk.jobs["c1"]
        fork = job.result["workspace"]
        self.assertEqual(self.p.spots, [])  # queued at the verdict, not run in the judgement
        self.assertEqual(self.row("c1")["state"], "queued")
        self.tick()
        self.tick()
        self.assertEqual(self.p.spots, [(fork, {"spot": 1, "spot_budget": 1080.0})])
        self.assertEqual(states, [("done", True)])  # its verdict final, its result taken
        row = self.row("c1")
        self.assertEqual((row["state"], row["verdict"], row["job"]), ("done", "pass", "c1"))
        self.assertEqual(row["digest"], job.result["digest"])
        self.assertEqual((row["language"], row["musts"], row["spot_budget_s"]), ("0.32", 9, 1080.0))
        self.assertEqual((row["compute_ms"], row["run"]), (4200, "spot-1"))
        self.assertEqual(row["guard_spot"], SPOT)
        self.assertEqual(row["ledger_grades"], [{"requirement": "m2", "grade": "own"}])
        self.assertEqual(row["refusals"], [])
        self.assertEqual([x["code"] for x in row["exemptions"]], ["W0276"])
        self.assertEqual(row["narrowed"], [{"feature": "hook:hook.rib", "requirement": "m4"}])
        self.assertEqual(row["test_edits"], {"skipped": "not a command the platform runs"})
        self.assertIn("wall_ms", row)
        self.assertGreaterEqual(row["ended_ms"], row["verdict_ms"])
        kept = [r for r in self.archive.records("c1") if r["kind"] == "shadow-spot"]
        self.assertEqual([r["state"] for r in kept], ["done"])
        # the delivery is what it was: delivered, charged, scored once
        self.assertEqual(self.p.completed["c1"]["label"], "delivered")
        self.assertEqual(len(self.ledger.outcomes), 1)
        self.tick()
        self.assertEqual(len(self.p.spots), 1)  # never again

    def test_a_client_job_gets_none(self) -> None:
        self.submit("k1", calibration=False)
        self.tick()
        self.tick()
        assert self.desk.shadow is not None
        self.assertEqual((self.p.spots, self.desk.shadow.rows()), ([], []))

    def test_a_project_below_language_0_32_is_skipped(self) -> None:
        self.submit("c2", language="0.31")
        self.tick()
        self.tick()
        row = self.row("c2")
        self.assertEqual((row["state"], row["why"]), ("skipped", "language 0.31"))
        self.assertEqual(self.p.spots, [])

    def test_unknown_musts_leave_the_budget_to_watt(self) -> None:
        self.submit("c3", musts=[])
        self.tick()
        self.tick()
        self.assertEqual([a for _, a in self.p.spots], [{"spot": 1}])
        self.assertEqual(self.row("c3")["state"], "done")

    def test_a_platform_that_refuses_the_arguments_is_not_eligible(self) -> None:
        self.p.answer = PlatformError("test takes no spot", 400, "bad_args")
        self.submit("c4")
        self.tick()
        self.tick()
        row = self.row("c4")
        self.assertEqual(row["state"], "skipped")
        self.assertIn("the spot arguments were refused", row["why"])
        self.assertEqual(len(self.p.spots), 1)

    def test_a_watt_that_does_not_know_the_arguments_is_not_eligible(self) -> None:
        self.p.answer = {
            "state": "done",
            "ok": False,
            "error": "`watt test` takes project, k, mutate; not ['spot', 'spot_budget']",
        }
        self.submit("c5")
        self.tick()
        self.tick()
        self.assertEqual(self.row("c5")["state"], "skipped")

    def test_a_spot_check_its_allowance_ended_is_kept_as_budget(self) -> None:
        self.p.answer = {
            "state": "done",
            "ok": True,
            "run": "r",
            "data": {"guard_spot": {**SPOT, "ended": "budget"}},
        }
        self.submit("c6")
        self.tick()
        self.tick()
        self.assertEqual(self.row("c6")["state"], "budget")

    def test_a_run_past_its_wait_is_stopped_and_failed(self) -> None:
        self.p.answer = {"state": "running", "run": "slow-1"}
        self.submit("c7")
        self.tick()
        self.tick()
        row = self.row("c7")
        self.assertEqual((row["state"], row["why"]), ("failed", "not finished within 2880 s"))
        self.assertIn("slow-1", self.p.cancelled_runs)

    def test_a_failed_gate_is_looked_at_too_and_its_refusals_are_logged(self) -> None:
        self.p.answer = {
            "state": "done",
            "ok": False,
            "run": "r",
            "data": {
                "diagnostics": [{"severity": "error", "code": "W0848"}],
                "dependence": {"refusals": [R_UNREAD, R_OTHER], "limits": []},
            },
        }
        tr = trace({"ts": "t1", "digest_after": "d", "refusals": [R_UNREAD, R_FITTED]})
        self.submit(
            "c8",
            deliverable=False,
            extra={"refused": {"command": "test", "ledger": [R_FITTED]}},
            files={".watt/trace.jsonl": tr},
        )
        job = self.desk.jobs["c8"]
        self.assertEqual(job.result["label"], "not finished")
        self.tick()
        self.tick()
        row = self.row("c8")
        self.assertEqual((row["state"], row["verdict"]), ("failed", "fail"))
        self.assertEqual(row["why"], "no spot result: errors W0848")
        self.assertEqual(row["refusals"], [R_UNREAD])
        assert self.desk.shadow is not None
        logged = {r["code"]: r for r in self.desk.shadow.refusals("c8")}
        self.assertEqual(set(logged), {"W0848", "W0275"})
        self.assertEqual(logged["W0848"]["sources"], ["shadow", "trace"])
        self.assertEqual(logged["W0275"]["sources"], ["status", "trace"])
        self.assertEqual((logged["W0848"]["job"], logged["W0848"]["requirement"]), ("c8", "m1"))
        self.assertEqual(logged["W0848"]["feature"], "hook.tip")
        self.assertEqual(logged["W0275"]["param"], "gap")
        self.assertFalse(logged["W0848"]["exempt"])
        self.assertEqual(self.p.completed["c8"]["label"], "not finished")

    def test_nothing_starts_while_a_job_is_being_judged(self) -> None:
        self.submit("c9")
        self.desk.jobs["c9"].state = "judging"  # as if another judgement were going
        self.desk._judging.add("c9")
        self.desk._spawn_shadow()
        self.assertTrue(self.desk.wait_idle())
        self.assertEqual(self.p.spots, [])
        self.desk._judging.discard("c9")
        self.desk.jobs["c9"].state = "done"
        self.tick()
        self.tick()
        self.assertEqual(len(self.p.spots), 1)

    def test_it_waits_for_the_platform_to_take_the_result(self) -> None:
        taken = self.p.complete
        self.p.complete = lambda *_a, **_k: (_ for _ in ()).throw(  # type: ignore[method-assign]
            PlatformError("down", 503)
        )
        self.submit("c10")
        self.tick()
        self.tick()
        self.assertEqual(self.p.spots, [])
        self.assertEqual(self.row("c10")["state"], "queued")
        self.p.complete = taken  # type: ignore[method-assign]
        self.desk._outbox_retry.clear()
        self.tick()
        self.tick()
        self.assertEqual(len(self.p.spots), 1)

    def test_a_busy_lane_stops_the_shadow_run_which_goes_back_to_the_queue(self) -> None:
        going, release = threading.Event(), threading.Event()

        def slow(kw: dict[str, Any]) -> dict[str, Any]:
            going.set()
            kw["stop"].wait(5)
            release.wait(5)
            return {"state": "running", "run": "spot-9"}

        self.p.answer = slow
        self.submit("c11")
        self.desk.tick()
        self.desk.tick()
        self.assertTrue(going.wait(5))
        self.desk._shadow_give_way()
        release.set()
        self.assertTrue(self.desk.wait_idle())
        row = self.row("c11")
        self.assertEqual((row["state"], row["yields"]), ("queued", 1))
        self.assertNotIn("run", row)
        self.assertIn("spot-9", self.p.cancelled_runs)
        self.p.answer = None
        self.tick()
        self.assertEqual(len(self.p.spots), 1)  # not at once: it gave way for a while
        self.clock.t += 121
        self.tick()
        self.tick()
        self.assertEqual(self.row("c11")["state"], "done")

    def test_a_deleted_job_keeps_no_row(self) -> None:
        tr = trace({"ts": "t1", "digest_after": "d", "refusals": [R_UNREAD]})
        self.submit("c12", files={".watt/trace.jsonl": tr})
        self.tick()
        self.tick()
        assert self.desk.shadow is not None
        self.assertEqual(len(self.desk.shadow.refusals("c12")), 2)  # the refusal, the exemption
        self.desk.forget("c12")
        self.assertEqual(self.desk.shadow.rows("c12"), [])
        self.assertEqual(self.desk.shadow.refusals("c12"), [])
        self.assertFalse(self.desk.shadow.queue("c12", "d", "ws", "pass"))


class TestQueue(unittest.TestCase):
    """The queue by itself, on a store file."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clock = Clock()
        self.p = SpotPlatform()
        self.p.ws["f1"] = {
            "files": dict(GOOD),
            "deliverable": True,
            "status_extra": {"language": "0.32", "requirements": MUSTS},
        }
        self.store = Store(f"{self.tmp.name}/s.sqlite3")

    def shadow(self) -> Shadow:
        return Shadow(self.p, self.store, now_ms=lambda: int(self.clock() * 1000))

    def test_a_digest_is_queued_once(self) -> None:
        s = self.shadow()
        digest = self.p.digest("f1")
        self.assertTrue(s.queue("j", digest, "f1", "pass"))
        self.assertFalse(s.queue("j", digest, "f1", "pass"))
        s.work(s.take())
        self.assertEqual(s.rows("j")[0]["state"], "done")
        self.assertFalse(s.queue("j", digest, "f1", "pass"))  # nor once it ended
        self.assertFalse(self.shadow().queue("j", digest, "f1", "fail"))  # nor after a restart
        self.assertEqual(len(self.p.spots), 1)
        self.assertFalse(s.queue("j", "", "f1", "pass"))  # no digest, nothing to key on

    def test_a_row_that_waited_a_day_is_dropped(self) -> None:
        s = self.shadow()
        s.queue("j", self.p.digest("f1"), "f1", "pass")
        self.clock.t += WAIT_MAX_MS / 1000 - 1
        self.assertEqual(s.take(lambda _row: False), "")
        self.assertEqual(s.rows("j")[0]["state"], "queued")
        self.clock.t += 1
        self.assertEqual(s.take(lambda _row: False), "")
        row = s.rows("j")[0]
        self.assertEqual((row["state"], row["why"]), ("dropped", "waited 24 h after its verdict"))
        self.assertEqual(s.take(), "")
        self.assertEqual(self.p.spots, [])

    def test_a_queued_row_survives_a_restart_and_runs_once(self) -> None:
        self.shadow().queue("j", self.p.digest("f1"), "f1", "pass")
        self.store.close()
        self.store = Store(f"{self.tmp.name}/s.sqlite3")
        s = self.shadow()
        self.assertEqual(list(s.pending), [f"j|{self.p.digest('f1')}"])
        s.work(s.take())
        self.assertEqual(s.rows("j")[0]["state"], "done")
        self.assertEqual(self.shadow().take(), "")
        self.assertEqual(len(self.p.spots), 1)

    def test_a_run_a_restart_left_going_is_waited_for_again_not_started_twice(self) -> None:
        s = self.shadow()
        s.queue("j", self.p.digest("f1"), "f1", "pass")
        self.p.answer = PlatformError("gateway", 502)  # the poll fails: our side
        s.work(s.take())
        row = s.rows("j")[0]
        self.assertEqual((row["state"], row["tries"]), ("queued", 1))
        self.p.answer = None

        def running(kw: dict[str, Any]) -> dict[str, Any]:
            kw["on_run"]("spot-7")
            raise PlatformError("gateway", 502)

        self.p.answer = running
        self.clock.t += 61
        s.work(s.take())
        row = s.rows("j")[0]
        self.assertEqual((row["state"], row["run"]), ("running", "spot-7"))
        self.clock.t += 121
        s2 = self.shadow()  # the restart
        s2.work(s2.take())
        self.assertEqual(self.p.seen, [("attach", "spot-7")])
        self.assertEqual(len(self.p.spots), 2)  # the two starts above, none after the restart
        self.assertEqual(s2.rows("j")[0]["state"], "done")

    def test_ended_rows_and_refusals_are_pruned_and_pending_ones_kept(self) -> None:
        s = self.shadow()
        s.queue("j", self.p.digest("f1"), "f1", "pass")
        s.work(s.take())
        s.queue("k", "d2", "f1", "pass")
        s.log_refusals("j", [R_UNREAD], "trace")
        self.assertEqual(len(self.store.items(NS_REFUSALS)), 2)
        self.clock.t += KEEP_MS / 1000 + 3600
        self.assertEqual(s.prune(), 3)
        self.assertEqual(list(self.store.items(NS_RUNS)), ["k|d2"])
        self.assertEqual(self.store.items(NS_REFUSALS), {})
        self.assertEqual(s.prune(), 0)  # at most once an hour

    def test_a_fork_that_moved_on_is_not_looked_at(self) -> None:
        s = self.shadow()
        s.queue("j", "another-digest", "f1", "pass")
        s.work(s.take())
        row = s.rows("j")[0]
        self.assertEqual(row["state"], "failed")
        self.assertEqual(row["why"], "the fork is no longer at the gate's digest")
        self.assertEqual(self.p.spots, [])


class ShadowRig(Rig):
    def boot(self) -> Desk:
        self.store = Store(self.path)
        ledger = Ledger(report_dir=self.reports, store=self.store)
        self.desk = Desk(
            self.p,
            ledger,
            registered=lambda: self.reg,
            clock=self.clock,
            rng=random.Random(3),  # noqa: S311 -- a test's seed
            store=self.store,
            excluded=[OWNER],
            shadow_spot=True,
        )
        return self.desk


class TestRestartAndTimeouts(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.r = ShadowRig(self.tmp.name, SpotPlatform())
        self.r.admit(A, B, C)
        self.r.poll(A, B, C)

    def tearDown(self) -> None:
        if self.r.desk is not None:
            self.r.desk.stop()
        self.tmp.cleanup()

    def judged(self, job: str) -> Desk:
        self.r.p.queue.append({"job": job, "brief": "A wall hook.", "calibration": CAL})
        self.r.tick()
        hk, w = self.r.holder(job)
        desk = self.r.desk
        assert desk is not None
        desk.accept(hk, job)
        self.r.p.work(w["workspace"], GOOD, deliverable=True)
        self.r.p.ws[w["workspace"]]["status_extra"] = {"language": "0.32", "requirements": MUSTS}
        desk.submit(hk, job, w["workspace"], "d")
        return desk

    def test_a_check_queued_before_a_restart_runs_once_after_it(self) -> None:
        desk = self.judged("q1")
        wait_state(desk, "q1", ("done",))
        desk.wait_idle()
        assert isinstance(self.r.p, SpotPlatform)
        self.assertEqual(self.r.p.spots, [])
        desk = self.r.restart()
        self.r.tick()
        self.r.tick()
        assert desk.shadow is not None
        self.assertEqual([r["state"] for r in desk.shadow.rows("q1")], ["done"])
        desk = self.r.restart()
        self.r.tick()
        self.r.tick()
        self.assertEqual(len(self.r.p.spots), 1)

    def test_a_guard_run_stopped_at_its_budget_is_counted_and_old_rows_stay(self) -> None:
        desk = self.judged("old")
        wait_state(desk, "old", ("done",))
        desk.wait_idle()
        assert self.r.store is not None
        before = self.r.store.db.execute(
            "SELECT v FROM kv WHERE ns = 'job' AND k = 'old'"
        ).fetchone()[0]
        self.assertEqual(json.loads(before)["attempts"][0]["gate_timeouts"], 0)
        real, lines = self.r.p.run, []
        desk.log = lines.append

        def slow(ws: str, command: str, args: Any = None, **kw: Any) -> dict[str, Any]:
            if command == "report":
                return {"state": "running", "run": "guard-1"}
            return real(ws, command, args, **kw)

        self.r.p.run = slow  # type: ignore[method-assign]
        desk = self.judged("t1")
        desk.wait_idle()
        a = desk.jobs["t1"].attempts[0]
        self.assertEqual((a.gate_timeouts, desk.jobs["t1"].state), (1, "judging"))
        self.assertIn("guard-1", self.r.p.cancelled_runs)  # stopped by the validator, and counted
        said = [json.loads(x.split(" ", 1)[1]) for x in lines if x.startswith("job-event ")]
        timeouts = [e for e in said if e["event"] == "gate-timeout"]
        self.assertEqual(
            [(e["job"], e["limit"], e["timeouts"], e["again"]) for e in timeouts],
            [("t1", "budget", 1, True)],
        )
        assert self.r.store is not None
        self.assertEqual(self.r.store.get("job", "t1")["attempts"][0]["gate_timeouts"], 1)
        desk = self.r.restart()  # the count is in the store: judged again, with the most budget
        st = wait_state(desk, "t1", ("done",))
        self.assertEqual(st["result"]["label"], "not finished")
        self.assertEqual(desk.jobs["t1"].attempts[0].gate_timeouts, 2)  # the larger budget too
        desk.wait_idle()
        assert self.r.store is not None
        kept = self.r.store.get("job", "t1")
        self.assertEqual(kept["attempts"][0]["gate_timeouts"], 2)
        after = self.r.store.db.execute(
            "SELECT v FROM kv WHERE ns = 'job' AND k = 'old'"
        ).fetchone()[0]
        self.assertEqual(after, before)  # a row of before is left as it was


if __name__ == "__main__":
    unittest.main()
