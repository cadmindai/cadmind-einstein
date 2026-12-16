"""The builder clock (owner 2026-12-16): a job's 6 hours are the builder's own time -- the time its
workspace's Watt runs go or wait does not count -- within a 24-hour wall-clock ceiling, and the
validator reads that clock from the platform with its own key (Watt's record), never from the miner.
The validator's own guard run is no longer cut at 3 hours: it has up to the ceiling, and it is
outside the builder's compute budget (owner 2026-12-17: Watt gives the validator's copy none)."""

from __future__ import annotations

import random
from typing import Any

from cadmind_einstein.agent_miner import AgentRun, BuilderClock
from cadmind_einstein.desk import (
    GATE_RUN_MAX_S,
    GUARD_TIMEOUT,
    JOB_CEILING_S,
    JOB_DEADLINE_S,
    Desk,
)
from cadmind_einstein.scoring import Ledger
from tests.test_einstein import GOOD, A, B, C, Clock, FakePlatform, TestDesk, wait_state

H = 3_600_000


class ClockPlatform(FakePlatform):
    """The platform answering each workspace's builder clock as Watt measured it (``clocks``);
    one with no entry answers none (an older platform or Watt)."""

    def __init__(self) -> None:
        super().__init__()
        self.clocks: dict[str, dict[str, Any]] = {}
        self.read: list[str] = []

    def state(self, ws: str) -> dict[str, Any]:
        self.read.append(ws)
        return {"workspace": ws, **({"clock": self.clocks[ws]} if ws in self.clocks else {})}


class TestBuilderClock(TestDesk):
    def setUp(self) -> None:
        self.p = ClockPlatform()
        self.clock = Clock()
        self.ledger = Ledger(hour_ms=3_600_000)
        self.reg = [A, B, C]
        self.desk = Desk(
            self.p,
            self.ledger,
            registered=lambda: self.reg,
            clock=self.clock,
            rng=random.Random(7),  # noqa: S311 -- a test's seed
        )
        for hk in (A, B, C):
            self.desk.agent_key(hk)
            self.desk.miners[hk].admitted = True

    def working(self, job: str = "c1") -> tuple[str, str, int]:
        self.poll(A, B, C)
        self.enqueue({"job": job, "brief": "A wall hook for my coat."})
        hk, w = self.assigned()
        out = self.desk.accept(hk, job)
        self.assertEqual(out["builder_s"], JOB_DEADLINE_S)
        self.assertEqual(out["ceiling_ms"] - out["accepted_ms"], JOB_CEILING_S * 1000)
        self.p.work(w["workspace"], GOOD, deliverable=True)
        return hk, w["workspace"], out["accepted_ms"]

    def at(self, ms: int) -> None:
        self.clock.t = ms / 1000

    def test_watt_time_moves_the_deadline_and_the_builder_goes_on(self) -> None:
        hk, ws, t0 = self.working()
        self.p.clocks[ws] = {"watt_ms": 2 * H, "running": False, "cpu_s": 9000.0}
        self.at(t0 + 6 * H + 1000)  # 6 h of wall time, 2 of them Watt's
        self.tick()
        self.assertEqual(self.desk.status("c1")["state"], "working")
        self.assertEqual(self.desk.jobs["c1"].current.deadline_ms, t0 + 8 * H)
        self.assertEqual(self.desk.work(hk)["deadline_ms"], t0 + 8 * H)
        self.assertEqual(self.p.read, [ws])  # read with the validator's own key, once
        self.desk.submit(hk, "c1", ws, "d")  # still in time
        st = wait_state(self.desk, "c1", ("done",))
        self.assertEqual(st["result"]["label"], "delivered")

    def test_nothing_is_read_before_the_deadline_known_so_far(self) -> None:
        _, _ws, t0 = self.working()
        self.at(t0 + 5 * H)
        self.tick()
        self.assertEqual(self.p.read, [])

    def test_past_the_builders_own_hours_the_attempt_is_judged(self) -> None:
        _, ws, t0 = self.working()
        self.p.clocks[ws] = {"watt_ms": H, "running": False}
        self.at(t0 + 7 * H + 1000)  # 6 h of its own and 1 h of Watt's, and a second
        self.tick()
        self.assertTrue(self.desk.wait_idle())
        self.assertNotEqual(self.desk.status("c1")["state"], "working")
        self.assertTrue(self.p.ws[ws]["frozen"])

    def test_a_run_going_pauses_the_clock(self) -> None:
        _, ws, t0 = self.working()
        self.p.clocks[ws] = {"watt_ms": 30 * 60_000, "running": True}
        self.at(t0 + 6 * H + 31 * 60_000)  # the run's 30 min so far, and one more minute
        self.tick()
        self.assertEqual(self.desk.status("c1")["state"], "working")
        a = self.desk.jobs["c1"].current
        self.assertEqual(a.deadline_ms, t0 + 6 * H + 31 * 60_000 + 60_000)  # read again in a minute

    def test_the_ceiling_ends_it_whatever_watt_took(self) -> None:
        _, ws, t0 = self.working()
        self.p.clocks[ws] = {"watt_ms": 23 * H, "running": True}
        self.at(t0 + 6 * H + 1000)
        self.tick()
        self.assertEqual(self.desk.jobs["c1"].current.deadline_ms, t0 + JOB_CEILING_S * 1000)
        self.at(t0 + JOB_CEILING_S * 1000 + 1)
        self.tick()
        self.assertNotEqual(self.desk.status("c1")["state"], "working")

    def test_a_platform_with_no_clock_keeps_todays_deadline(self) -> None:
        _, _ws, t0 = self.working()
        self.at(t0 + 6 * H + 1000)
        self.tick()
        self.assertTrue(self.desk.wait_idle())
        self.assertNotEqual(self.desk.status("c1")["state"], "working")

    def test_the_miners_word_moves_nothing(self) -> None:
        """A miner cannot move its deadline: the only clock read is the platform's, for the job's
        own workspace (a submit carries no time, and work's fields are the validator's)."""
        _, ws, t0 = self.working()
        self.at(t0 + 6 * H + 1000)
        self.tick()
        self.assertTrue(self.desk.wait_idle())
        self.assertEqual(self.p.read, [ws])
        self.assertNotEqual(self.desk.status("c1")["state"], "working")

    def test_the_validators_guard_has_up_to_the_ceiling(self) -> None:
        _, _, t0 = self.working()
        a = self.desk.jobs["c1"].current
        self.at(t0 + 2 * H)
        self.assertEqual(self.desk._gate_max_s(a), (JOB_CEILING_S * 1000 - 2 * H) / 1000)
        self.at(t0 + 23 * H)  # handed over near its ceiling: still today's 3 h
        self.assertEqual(self.desk._gate_max_s(a), GATE_RUN_MAX_S)

    def test_a_guard_stopped_at_the_jobs_compute_budget_does_not_pass(self) -> None:
        # The validator's copy has no compute budget (Watt, owner 2026-12-17); should a Watt ever
        # stop the gate's run for one, the attempt is not passed and the run is not repeated.
        real, reports = self.p.run, []

        def budget(ws: str, command: str, args: Any = None, **kw: Any) -> dict[str, Any]:
            if command == "report":
                reports.append(kw.get("budget_s"))
                return {"state": "done", "ok": False, "stopped": "compute_budget", "run": "run-9"}
            return real(ws, command, args, **kw)

        self.p.run = budget  # type: ignore[method-assign]
        hk, ws, _ = self.working()
        self.desk.submit(hk, "c1", ws, "d")
        st = wait_state(self.desk, "c1", ("queued", "done"))
        self.assertEqual(len(reports), 1)  # never run again: a design this heavy is as heavy again
        self.assertEqual(st["result"]["label"], "not finished")
        self.assertEqual(st["result"].get("gate_code"), GUARD_TIMEOUT)


def test_the_miner_is_told_the_moved_deadline_up_to_the_ceiling() -> None:
    moved: list[float] = []
    said = iter([None, 600.0, 600.4, 99_999.0])
    clock = BuilderClock.of(
        {"builder_s": 21600, "accepted_ms": 1_000_000, "ceiling_ms": 1_000_000 + 24 * H},
        read=lambda: next(said),
        on_move=moved.append,
    )
    assert clock is not None
    for _ in range(4):
        clock.poll()
    assert moved == [600.0, 18 * 3600.0]  # a read that failed moves nothing; at most the ceiling
    assert clock() == 18 * 3600.0
    assert BuilderClock.of({"deadline_ms": 5}, read=lambda: 0.0, on_move=moved.append) is None


def test_the_agents_wait_goes_on_by_what_the_clock_gave(tmp_path: Any) -> None:
    run = AgentRun(["sleep", "1.5"], cwd=tmp_path, stdin=None)
    _, _, timed_out = run.wait(0.5, lambda: 5.0)
    assert timed_out is False
