"""The gate on a miner's record that is a spot check: the validator's own ``watt test --spot`` and
then the delivery's files, never the guard; and every guard record gated as before."""

from __future__ import annotations

from typing import Any

from cadmind_einstein.desk import Attempt
from cadmind_einstein.platform import PlatformError
from tests.test_einstein import GOOD, wait_state
from tests.test_shadow_spot import CAL, MUSTS, Base, SpotPlatform

MINERS, OURS = "sha256:miner-spot", "sha256:validator-spot"
REPLACED = {
    "severity": "error",
    "code": "W0000",
    "found": "the spot check replaces the mutation guard on this bench: nothing was run",
}


def kind(seed: str) -> dict[str, Any]:
    return {"guard_draw": {"kind": "spot", "seed": seed, "sampled": None}}


class SpotRecordPlatform(SpotPlatform):
    """A platform whose Watt records a clean ``test`` with ``spot``, and refuses the guard."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[tuple[str, dict[str, Any]]] = []
        self.spot: dict[str, Any] = {}
        """what the validator's spot check answers otherwise than a clean one"""
        self.wrong: dict[str, Any] = {}
        self.kws: list[dict[str, Any]] = []

    def spot_answer(self, ws: str) -> dict[str, Any]:
        found = {
            "seed": OURS,
            "digest": self.digest(ws),
            "ended": "done",
            "recorded": True,
            "floor": {"clean": True},
            **self.wrong,
        }
        got = {"state": "done", "ok": True, "run": "spot-1", "data": {"guard_spot": found}}
        got = {**got, **self.spot}
        if got["ok"] and found["recorded"] is True:
            self.ws[ws]["deliverable"] = True
            self.ws[ws]["status_extra"] = {**self.ws[ws].get("status_extra", {}), **kind(OURS)}
        return got

    def run(self, ws: str, command: str, args: Any = None, **kw: Any) -> dict[str, Any]:
        if command in ("test", "report"):
            self.asked.append((command, dict(args or {})))
            self.kws.append(kw)
            if (args or {}).get("mutate"):
                return {"state": "done", "ok": False, "data": {"diagnostics": [REPLACED]}}
        if command == "test":
            if kw.get("on_run"):
                kw["on_run"]("spot-1")
            self.ws_of_run = ws
            return self.spot_answer(ws)
        return super().run(ws, command, args, **kw)


class SpotGateTests(Base):
    platform = SpotRecordPlatform

    def hand_over(self, job: str, **kw: Any) -> str:
        return self.submit(job, extra=kind(MINERS), **kw)

    def result(self, job: str) -> dict[str, Any]:
        return dict(self.desk.jobs[job].result or {})

    def test_the_validators_own_spot_check_then_the_files_and_never_the_guard(self) -> None:
        self.hand_over("g1")
        self.assertEqual(self.result("g1")["label"], "delivered")
        self.assertEqual(
            self.p.asked, [("test", {"spot": True, "spot_budget": 1080.0}), ("report", {})]
        )
        # given its own allowance and what the plain tests may take, at least
        self.assertGreaterEqual(self.p.kws[0]["budget_s"], 1080.0 + 1800.0)
        a = self.desk.jobs["g1"].attempts[0]
        self.assertEqual((a.gate_spot, a.gate_run), (OURS, ""))

    def test_no_shadow_check_after_it(self) -> None:
        self.hand_over("g2")
        self.assertEqual(self.result("g2")["label"], "delivered")
        for _ in range(3):
            self.tick()
        self.assertEqual(len(self.p.asked), 2)
        assert self.desk.shadow is not None
        self.assertEqual(self.desk.shadow.rows("g2"), [])

    def refused(self, job: str, words: str) -> None:
        self.hand_over(job)
        self.assertEqual(self.result(job)["label"], "not finished")
        a = self.desk.jobs[job].attempts[0]
        self.assertEqual(a.kind, "gate")
        self.assertIn(words, a.outcome)
        self.assertNotIn(("report", {}), self.p.asked)  # nothing is delivered from it

    def test_a_design_its_own_check_refuses_does_not_pass(self) -> None:
        d = {"severity": "error", "code": "W0850", "found": "R.holds: its tests notice nothing"}
        self.p.spot = {"ok": False, "data": {"diagnostics": [d]}}
        self.refused("g3", "own spot check found errors in this design: W0850 R.holds")
        self.assertEqual(self.result("g3")["cause"]["codes"], ["W0850"])

    def test_a_check_that_recorded_nothing_or_another_design_does_not_pass(self) -> None:
        for n, wrong in enumerate(
            (
                {"recorded": False},
                {"recorded": None},
                {"floor": {"clean": False}},
                {"floor": None},
                {"digest": "sha256:another"},
                {"seed": ""},
            )
        ):
            with self.subTest(wrong):
                self.p.wrong, self.p.asked = wrong, []
                self.refused(f"g4-{n}", "own spot check did not record this design")

    def test_a_record_that_is_still_the_miners_does_not_pass(self) -> None:
        real = self.p.run

        def kept(ws: str, command: str, args: Any = None, **kw: Any) -> dict[str, Any]:
            got = real(ws, command, args, **kw)
            if command == "report":
                self.p.ws[ws]["status_extra"].update(kind(MINERS))
            return got

        self.p.run = kept  # type: ignore[method-assign]
        self.hand_over("g5")
        self.assertEqual(self.result("g5")["label"], "not finished")
        self.assertIn(
            "not the validator's own spot check", self.desk.jobs["g5"].attempts[0].outcome
        )

    def judging(self, job: str) -> Any:
        """Hand a job over whose judgement is then retried on the validator's side."""
        for hk in self.reg:
            self.desk.work(hk)
        self.p.queue.append({"job": job, "brief": "A wall hook.", "calibration": CAL})
        self.tick()
        hk, w = next((h, x) for h in self.reg if (x := self.desk.work(h))["job"] == job)
        self.desk.accept(hk, job)
        self.p.work(w["workspace"], GOOD, deliverable=True)
        status = {"language": "0.32", "requirements": MUSTS, **kind(MINERS)}
        self.p.ws[w["workspace"]]["status_extra"] = status
        self.desk.submit(hk, job, w["workspace"], "d")
        self.assertTrue(self.desk.wait_idle())
        self.assertEqual(self.desk.status(job)["state"], "judging")
        return self.desk.jobs[job].attempts[0]

    def again(self, job: str) -> None:
        self.desk._retry_at.clear()
        self.tick()
        wait_state(self.desk, job, ("done",))
        self.assertTrue(self.desk.wait_idle())

    def test_a_retried_judgement_takes_the_spot_check_up_again(self) -> None:
        real, lost = self.p.run, []

        def lose(ws: str, command: str, args: Any = None, **kw: Any) -> dict[str, Any]:
            got = real(ws, command, args, **kw)
            if command == "test" and not lost:
                lost.append(got)
                raise PlatformError("no answer", 502, "bad_gateway")
            return got

        self.p.run = lose  # type: ignore[method-assign]
        attached: list[str] = []

        def attach(run: str, **_: Any) -> dict[str, Any]:
            attached.append(run)
            return dict(lost[0])

        self.p.attach = attach  # type: ignore[method-assign]
        a = self.judging("g6")
        self.assertEqual((a.gate_run, a.gate_spot), ("spot-1", "run"))
        self.again("g6")
        self.assertEqual(self.result("g6")["label"], "delivered")
        self.assertEqual(attached, ["spot-1"])
        self.assertEqual([c for c, _ in self.p.asked], ["test", "report"])

    def test_a_retried_judgement_takes_the_files_run_up_again(self) -> None:
        real, lost = self.p.run, []

        def lose(ws: str, command: str, args: Any = None, **kw: Any) -> dict[str, Any]:
            got = real(ws, command, args, **kw)
            if command == "report" and not lost:
                kw["on_run"]("files-1")
                lost.append(got)
                raise PlatformError("no answer", 502, "bad_gateway")
            return got

        self.p.run = lose  # type: ignore[method-assign]
        self.p.attach = lambda run, **_: {"state": "done", "ok": True, "run": run, "data": {}}  # type: ignore[method-assign]
        a = self.judging("g7")
        self.assertEqual((a.gate_run, a.gate_spot), ("files-1", OURS))
        self.again("g7")
        self.assertEqual(self.result("g7")["label"], "delivered")
        self.assertEqual([c for c, _ in self.p.asked], ["test", "report"])  # neither run twice

    def test_a_files_run_that_never_started_does_not_repeat_the_check(self) -> None:
        real, lost = self.p.run, []

        def busy(ws: str, command: str, args: Any = None, **kw: Any) -> dict[str, Any]:
            if command == "report" and not lost:
                lost.append(1)
                raise PlatformError("busy", 503, "")
            return real(ws, command, args, **kw)

        self.p.run = busy  # type: ignore[method-assign]
        a = self.judging("g8")
        self.assertEqual((a.gate_run, a.gate_spot), ("", OURS))
        self.again("g8")
        self.assertEqual(self.result("g8")["label"], "delivered")
        self.assertEqual([c for c, _ in self.p.asked], ["test", "report"])

    def test_a_check_out_of_allowance_is_run_once_more_with_the_most(self) -> None:
        self.p.wrong = {"recorded": False, "ended": "budget"}
        a = self.judging("g9")
        self.assertEqual(a.gate_timeouts, 1)
        self.p.wrong = {}
        self.again("g9")
        self.assertEqual(self.result("g9")["label"], "delivered")
        self.assertEqual(
            [x["spot_budget"] for c, x in self.p.asked if c == "test"], [1080.0, 3600.0]
        )

    def test_out_of_allowance_twice_ends_as_a_run_that_did_not_finish(self) -> None:
        self.p.wrong = {"recorded": False, "ended": "budget"}
        self.judging("g10")
        self.again("g10")
        self.assertEqual(self.result("g10")["label"], "not finished")
        self.assertEqual(self.result("g10")["gate_code"], "guard_timeout")
        self.assertEqual([c for c, _ in self.p.asked], ["test", "test"])

    def test_a_guard_record_is_never_gated_by_a_spot_check(self) -> None:
        """By the record alone: a full guard's gets the files only, a sampled one the guard."""
        for job, draw, want in (
            ("g11", {"sampled": [9, 9], "seed": "digest"}, ("report", {})),
            (
                "g12",
                {"sampled": [3, 9], "seed": MINERS},
                ("report", {"mutate": True, "full": True}),
            ),
        ):
            self.p.asked = []
            self.submit(job, extra={"guard_draw": draw}, calibration=False)
            self.assertEqual(self.p.asked[0], want)
            self.assertFalse(any(c == "test" for c, _ in self.p.asked))
            self.assertEqual(self.desk.jobs[job].attempts[0].gate_spot, "")
            self.desk._final.discard(job)
            row = next(r for k, j, r in self.desk._rows() if (k, j) == ("job", job))
            self.assertNotIn("gate_spot", row["attempts"][0])  # stored as before this release

    def test_a_reported_refusal_is_decided_by_the_spot_check_where_the_guard_is_refused(
        self,
    ) -> None:
        """A miner whose runs the platform refused holds no record that says which check its Watt
        takes: Watt's own refusal of the guard says it."""
        for ok in (True, False):
            with self.subTest(ok=ok):
                self.p.asked = []
                self.p.spot = {} if ok else {"ok": False, "data": {}}
                ws = f"f-{ok}"
                self.p.ws[ws] = {
                    "files": dict(GOOD),
                    "deliverable": False,
                    "frozen": False,
                    "status_extra": {"requirements": MUSTS},
                }
                a = Attempt("hk", "w", 0, 0, host_refused="result refused")
                verdict = self.desk._gate(ws, None, a)
                self.assertEqual(verdict["deliverable"], ok, verdict)
                self.assertEqual(self.p.asked[0], ("report", {"mutate": True, "full": True}))
                self.assertEqual(self.p.asked[1][0], "test")
                if not ok:
                    self.assertIn("did not recur", verdict["error"])
