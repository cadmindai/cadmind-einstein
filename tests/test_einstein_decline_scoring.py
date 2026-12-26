"""A right decline is neutral (0.6.9; a miner's report 2026-11-13: it declined three briefs that
said nothing to build, each still scored 0, and its router record sat at 0.35 against 0.50).

- A **confirmed decline** (the job ended declined: every substantive attempt a rejection, from
  ``second_opinion.coldkeys`` distinct coldkeys) voids its rejections: out of the records, the
  weights, the averages, the rejection telemetry and the abuse rule; published, recomputable.
- A rejection whose job is still open is a 0 and a rejection until the job ends.
- A rejection another owner's miner then delivered stays a 0 and counts as overturned.
- One owner's hotkeys running the fleet out of other owners confirm nothing.
- The operator's ``POST /v1/operator/void {job, reason}`` voids a job's rejections by hand, saved
  across a restart, idempotent, logged; deliveries are never touched.
"""

from __future__ import annotations

import json
import random
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

import bittensor.http_auth as btauth

from cadmind_einstein import onboarding
from cadmind_einstein.desk import AbusePolicy, Desk, DeskError, SecondOpinion
from cadmind_einstein.scoring import (
    HOUR_MS,
    UNRATED,
    JobOutcome,
    Ledger,
    recompute,
    record,
    score_all,
    standing,
)
from cadmind_einstein.service import serve
from cadmind_einstein.stats import MinerStats
from cadmind_einstein.store import Store
from tests.test_einstein import GOOD, VALIDATOR, A, B, C, Clock, FakePlatform

TOKEN = "t" * 32
NOTHING = "@device_1 @device_2 @device_3 @device_4"


class TestTheRule(unittest.TestCase):
    def test_a_void_outcome_is_no_job_of_its_miner(self) -> None:
        now = 10 * HOUR_MS
        jobs = score_all(
            [
                JobOutcome(job="j1", hotkey=A, ended_ms=now, kind="reject", void="declined"),
                JobOutcome(job="j2", hotkey=A, ended_ms=now, kind="reject"),
                JobOutcome(job="j3", hotkey=B, ended_ms=now, kind="reject", void="operator: x"),
            ]
        )
        self.assertEqual([o.s for o in jobs], [0.0, 0.0, 0.0])  # never points
        self.assertEqual(jobs[0].parts, {"failed": "reject", "void": "declined", "event": "void"})
        # A: one counted job (a 0) padded with nine unrated; B: none, so unrated
        self.assertEqual(record(jobs, now), {A: round(9 * UNRATED / 10, 6)})
        weight, average = standing(jobs, now)
        self.assertEqual((weight, average), ({A: 0.0}, {A: 0.0}))

    def test_three_void_rejections_leave_the_record_unrated(self) -> None:
        now = 10 * HOUR_MS
        rejects = [JobOutcome(job=f"j{i}", hotkey=A, ended_ms=now, kind="reject") for i in range(3)]
        delivered = [
            JobOutcome(job=f"d{i}", hotkey=A, ended_ms=now, kind="pass", deliverable=True)
            for i in range(5)
        ]
        jobs = score_all(rejects + delivered)
        self.assertEqual(record(jobs, now)[A], round((5 * 0.5 + 2 * 0.5) / 10, 6))  # 0.35
        for o in rejects:
            o.void = "operator: the briefs said nothing to build"
        self.assertEqual(record(score_all(jobs), now)[A], UNRATED)  # 0.50

    def test_a_report_publishes_the_void_and_recompute_agrees(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            ledger = Ledger(report_dir=Path(d))
            now = 10 * HOUR_MS
            ledger.add(JobOutcome(job="j1", hotkey=A, ended_ms=now, kind="reject"))
            ledger.add(JobOutcome(job="j2", hotkey=A, ended_ms=now, kind="pass", deliverable=True))
            self.assertEqual([o.hotkey for o in ledger.void("j1", "declined")], [A])
            self.assertEqual(ledger.void("j1", "again"), [])  # the first reason stays
            rep = ledger.report(now, {A: 1}, owner_hotkey="owner", admitted=[A], reachable=[A])
            self.assertEqual(rep["average"], {A: 0.5})  # the void rejection is no job
            row = next(r for r in rep["jobs"] if r["job"] == "j1")
            self.assertEqual(row["void"], "declined")
            again = recompute(json.loads((Path(d) / f"hour-{rep['hour']}.json").read_text()))
            self.assertTrue(again["matches_published"])
            self.assertEqual(again["mismatches"], [])


class _Rig(unittest.TestCase):
    """Three miners of three owners (unless ``cold`` says otherwise), on a store."""

    cold: dict[str, str] = {A: "owner-a", B: "owner-b", C: "owner-c"}  # noqa: RUF012
    hotkeys: tuple[str, ...] = (A, B, C)

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.p, self.clock = FakePlatform(), Clock()
        self.logs: list[str] = []
        self.boot()

    def boot(self, **kw: Any) -> Desk:
        self.store = Store(Path(self.tmp.name) / "s.sqlite3")
        self.ledger = Ledger(store=self.store)
        self.desk = Desk(
            self.p,
            self.ledger,
            registered=lambda: list(self.hotkeys),
            clock=self.clock,
            rng=random.Random(7),  # noqa: S311 -- a test's seed
            coldkeys=lambda: self.cold,
            second_opinion=kw.pop("second_opinion", SecondOpinion(wait_s=0.0)),
            abuse=kw.pop("abuse", AbusePolicy(rejections=False)),
            store=self.store,
            log=self.logs.append,
            max_inflight=8,
            **kw,
        )
        self.addCleanup(self.desk.stop)
        for hk in self.hotkeys:
            if not self.desk.miners.get(hk) or not self.desk.miners[hk].key_id:
                self.desk.agent_key(hk)
            self.desk.miners[hk].admitted = True
        return self.desk

    def restart(self) -> Desk:
        self.desk.stop()
        self.store.close()
        return self.boot()

    def only(self, *free: str) -> None:
        for hk in self.hotkeys:
            self.desk.miners[hk].blocked_until_ms = 0 if hk in free else self.desk.now_ms() + 10**9
            self.desk.work(hk)

    def tick(self) -> None:
        self.desk.tick()
        self.assertTrue(self.desk.wait_idle())

    def take(self, job: str, hk: str, *, new: bool = True) -> dict[str, Any]:
        if new:
            self.p.queue.append({"job": job, "brief": NOTHING})
        self.only(hk)
        self.tick()
        w = self.desk.work(hk)
        self.assertEqual(w.get("job"), job)
        return w

    def reject(self, job: str, hk: str, *, new: bool = True) -> None:
        self.take(job, hk, new=new)
        self.desk.reject(hk, job, "not-capable", "The brief names projects but no device.")
        self.assertTrue(self.desk.wait_idle())

    def deliver(self, job: str, hk: str) -> None:
        w = self.take(job, hk, new=False)
        self.desk.accept(hk, job)
        self.p.work(w["workspace"], GOOD, deliverable=True)
        self.desk.submit(hk, job, w["workspace"], "sha256:x")
        self.assertTrue(self.desk.wait_idle())
        self.assertEqual(self.desk.status(job)["result"]["label"], "delivered")

    def of(self, job: str) -> list[JobOutcome]:
        return sorted((o for o in self.ledger.outcomes if o.job == job), key=lambda o: o.ended_ms)


class TestConfirmedDeclines(_Rig):
    def test_two_owners_declining_void_both_rejections(self) -> None:
        self.reject("j1", A)
        # pending: the job is open, so the rejection is a 0 and a rejection for now
        self.assertEqual(self.desk.status("j1")["state"], "queued")
        (o,) = self.of("j1")
        self.assertEqual((o.s, o.void), (0.0, ""))
        self.assertEqual(self.ledger.records(self.desk.now_ms())[A], 0.45)
        self.assertEqual(self.desk.telemetry()[A]["rejected"], 1)
        self.clock.t += 60
        self.reject("j1", B, new=False)
        self.assertEqual(self.desk.status("j1")["result"]["label"], "declined")
        self.assertEqual([x.void for x in self.of("j1")], ["declined", "declined"])
        self.assertEqual(self.ledger.records(self.desk.now_ms()), {})  # both unrated again
        tel = self.desk.telemetry()
        self.assertEqual((tel[A]["rejected"], tel[B]["rejected"]), (0, 0))
        self.assertEqual((tel[A]["assigned"], tel[B]["assigned"]), (1, 1))  # still assigned
        # the miner's own stats do not count it as a rejection either
        doc = MinerStats(self.desk).docs([A])["miners"][A]
        self.assertEqual(doc["windows"]["24h"]["rejected"], 0)
        self.assertEqual(doc["windows"]["lifetime"]["rejected"], 0)
        # and a restart keeps it so
        self.restart()
        self.assertEqual([x.void for x in self.of("j1")], ["declined", "declined"])
        self.assertEqual(self.desk.telemetry()[A]["rejected"], 0)
        self.assertEqual(self.ledger.records(self.desk.now_ms()), {})

    def test_confirmed_declines_never_reach_the_abuse_rule(self) -> None:
        self.desk.abuse = AbusePolicy(rejections_min=2, rejection_ratio=0.0, overturned=0)
        for i in range(3):
            self.reject(f"j{i}", A)
            self.reject(f"j{i}", B, new=False)
            self.assertEqual(self.desk.status(f"j{i}")["result"]["label"], "declined")
            self.clock.t += 60
        self.assertEqual(self.desk.enforce(), [])
        # the same three handed back on jobs another miner then could do: shedding work, struck
        for i in range(3):
            self.reject(f"k{i}", A)
            self.deliver(f"k{i}", C)
            self.clock.t += 60
        acted = self.desk.enforce()
        self.assertEqual([x["hotkey"] for x in acted], [A])
        self.assertIn("rejections: 3 of 6", acted[0]["reason"])

    def test_a_decline_another_owner_delivered_stays_zero_and_overturned(self) -> None:
        self.reject("j1", A)
        self.deliver("j1", C)
        (rej, _) = self.of("j1")
        self.assertEqual((rej.kind, rej.s, rej.void), ("reject", 0.0, ""))
        self.assertEqual(self.desk.overturned.get(A), 1)
        self.assertEqual(self.desk.telemetry()[A]["rejected"], 1)

    def test_a_delivery_still_scores_as_before(self) -> None:
        self.reject("j1", A)
        self.deliver("j1", C)
        self.assertEqual(self.of("j1")[-1].s, UNRATED)
        self.assertEqual(self.ledger.records(self.desk.now_ms())[C], UNRATED)


class TestOneOwnerConfirmsNothing(_Rig):
    cold = {A: "owner", B: "owner"}  # noqa: RUF012
    hotkeys = (A, B)

    def test_one_owners_hotkeys_running_the_fleet_out_keep_their_zeros(self) -> None:
        self.desk.second_opinion = SecondOpinion(coldkeys=2, wait_s=0.0)
        self.reject("j1", A)
        self.reject("j1", B, new=False)
        self.tick()
        self.assertEqual(self.desk.status("j1")["result"]["label"], "declined")  # exhausted
        self.assertEqual([x.void for x in self.of("j1")], ["", ""])
        self.assertEqual(self.desk.telemetry()[A]["rejected"], 1)


class TestOperatorVoid(_Rig):
    def test_the_operator_voids_an_open_or_overturned_jobs_rejections(self) -> None:
        self.reject("j1", A)
        self.deliver("j1", C)  # overturned: a 0 and an overturn
        self.reject("j2", A)  # still open
        rec = self.ledger.records(self.desk.now_ms())[A]
        self.assertEqual(rec, round(8 * UNRATED / 10, 6))
        with self.assertRaises(DeskError) as e:
            self.desk.void("j1", "   ")
        self.assertEqual(e.exception.status, 400)
        with self.assertRaises(DeskError) as e:
            self.desk.void("nope", "x")
        self.assertEqual(e.exception.status, 404)
        out = self.desk.void("j1", "the brief said nothing to build")
        self.assertEqual(([v["hotkey"] for v in out["voided"]], out["already_void"]), ([A], 0))
        self.assertTrue(any("rejections voided by the operator" in x for x in self.logs))
        self.assertEqual(self.desk.overturned.get(A), 0)
        self.assertEqual(self.desk.telemetry()[A]["rejected"], 1)  # j2's still counts
        self.desk.void("j2", "the brief said nothing to build")
        self.assertEqual(self.desk.telemetry()[A]["rejected"], 0)
        self.assertEqual(self.desk.void("j2", "twice")["already_void"], 1)
        self.assertEqual(self.desk.telemetry()[A]["rejected"], 0)  # voiding twice: nothing
        self.assertNotIn(A, self.ledger.records(self.desk.now_ms()))
        # the delivery is untouched
        self.assertEqual(
            [(o.kind, o.void) for o in self.of("j1")],
            [("reject", "operator: the brief said nothing to build"), ("pass", "")],
        )
        # j2 is still open: a later delivery by another owner overturns nothing voided
        self.deliver("j2", C)
        self.assertEqual(self.desk.overturned.get(A), 0)
        # a restart keeps every void and every count
        self.restart()
        self.assertEqual(
            {o.void for o in self.ledger.outcomes if o.kind == "reject"},
            {"operator: the brief said nothing to build"},
        )
        self.assertEqual((self.desk.rejected.get(A), self.desk.overturned.get(A)), (0, 0))

    def test_a_void_below_a_strike_never_reads_negative(self) -> None:
        self.desk.abuse = AbusePolicy(rejections_min=2, rejection_ratio=0.0, overturned=0)
        self.reject("j1", A)
        self.deliver("j1", C)
        self.reject("j2", A)
        self.assertEqual([x["hotkey"] for x in self.desk.enforce()], [A])
        self.desk.void("j1", "a brief with nothing to build")
        self.assertEqual(self.desk.abuse_seen[A]["rejected"], self.desk.rejected[A])
        self.assertEqual(self.desk.enforce(), [])


class _VoidLiftRig(_Rig):
    """A disable built on rejections that are then voided (2026-12: a miner rightly declined
    jobs of an account later found abusive, other owners' miners delivered them, and three
    overturns disabled it for a day)."""

    def setUp(self) -> None:
        super().setUp()
        self.desk.abuse = AbusePolicy(rejections_min=100, overturned=3)
        for hk in self.hotkeys:
            self.desk.miners[hk].admission_ms = 1  # each passed its entry test

    def boot(self, **kw: Any) -> Desk:
        # a restart with a hotkey still blocked: its key lookup is refused, as a miner's would be
        real = Desk.agent_key

        def tolerant(desk: Desk, hk: str, *a: Any, **k: Any) -> Any:
            try:
                return real(desk, hk, *a, **k)
            except DeskError:
                return {}

        with mock.patch.object(Desk, "agent_key", tolerant):
            return super().boot(**kw)

    def overturn(self, *jobs: str, hk: str = A) -> None:
        for j in jobs:
            self.reject(j, hk)
            self.deliver(j, C)
            self.clock.t += 60

    def blocked(self, hk: str = A) -> bool:
        return self.desk.miners[hk].blocked_until_ms > self.desk.now_ms()


class TestAVoidLiftsTheDisableItWasBuiltOn(_VoidLiftRig):
    def test_three_overturned_then_one_voided_lifts_and_readmits(self) -> None:
        self.overturn("j0", "j1", "j2")
        acted = self.desk.enforce()
        self.assertEqual([(x["hotkey"], x["strike"]) for x in acted], [(A, 1)])
        self.assertTrue(self.blocked())
        self.assertFalse(self.desk.miners[A].admitted)
        self.assertEqual(self.desk.strike_basis[A]["rules"], ["overturned"])
        self.clock.t += 60
        self.desk.void("j0", "the account that sent it was suspended")
        self.assertFalse(self.blocked())
        self.assertEqual(self.desk.strikes.get(A, 0), 0)
        self.assertTrue(self.desk.miners[A].admitted)
        self.assertNotIn(A, self.desk.strike_basis)
        self.assertTrue(any(x.startswith("unblocked: " + A) for x in self.logs), self.logs)
        self.assertTrue(any("unblocked-by-void" in x for x in self.logs))
        self.assertEqual(self.desk.enforce(), [])  # the counts left do not strike again
        # the next strike is a first one again: a day, not two
        self.desk.agent_key(A)  # the miner asks for its key again, as usual
        self.overturn("k0", "k1", "k2")
        (again,) = self.desk.enforce()
        self.assertEqual((again["strike"], again["for_s"]), (1, 86_400.0))

    def test_four_overturned_and_one_voided_stays_blocked(self) -> None:
        self.overturn("j0", "j1", "j2", "j3")
        self.assertEqual([x["hotkey"] for x in self.desk.enforce()], [A])
        self.desk.void("j0", "x")
        self.assertTrue(self.blocked())
        self.assertEqual(self.desk.strikes.get(A), 1)
        self.assertEqual(self.desk.strike_basis[A]["overturned"], 3)
        self.desk.void("j1", "x")  # the second void takes it under the rule
        self.assertFalse(self.blocked())

    def test_a_disable_with_another_cause_is_not_lifted(self) -> None:
        self.overturn("j0", "j1", "j2")
        self.desk.copied[A] = 2  # and two copies, which alone disable
        (acted,) = self.desk.enforce()
        self.assertIn("copies", acted["reason"])
        self.desk.void("j0", "x")
        self.desk.void("j1", "x")
        self.assertTrue(self.blocked())
        self.assertEqual(self.desk.strikes.get(A), 1)

    def test_a_later_watt_suspension_keeps_the_block(self) -> None:
        self.overturn("j0", "j1", "j2")
        self.desk.enforce()
        self.desk._suspended(A)
        self.desk.void("j0", "x")
        self.assertTrue(self.blocked())

    def test_a_void_of_a_rejection_after_the_strike_lifts_nothing(self) -> None:
        self.overturn("j0", "j1", "j2")
        self.desk.enforce()
        self.clock.t += 60
        # a rejection the strike never counted (the block took the miner's key; recorded by hand)
        late = JobOutcome(job="late", hotkey=A, ended_ms=self.desk.now_ms(), kind="reject")
        self.ledger.add(late)
        self.desk.rejected[A] = self.desk.rejected.get(A, 0) + 1
        self.desk.void("late", "x")
        self.assertTrue(self.blocked())

    def test_a_basis_survives_a_restart(self) -> None:
        self.overturn("j0", "j1", "j2")
        self.desk.enforce()
        self.restart()
        self.assertEqual(self.desk.strike_basis[A]["rules"], ["overturned"])
        self.assertTrue(self.blocked())
        self.desk.void("j2", "x")
        self.assertFalse(self.blocked())

    def test_state_saved_before_bases_loads_and_is_never_lifted_by_a_void(self) -> None:
        self.overturn("j0", "j1", "j2")
        self.desk.enforce()
        self.desk.stop()
        meta = self.store.get("meta", "desk")
        meta.pop("strike_basis")
        self.store.put("meta", "desk", meta)
        self.store.close()
        self.boot()
        self.assertEqual(self.desk.strike_basis, {})
        self.assertTrue(self.blocked())
        self.desk.void("j0", "x")
        self.assertTrue(self.blocked())
        self.assertEqual(self.desk.strikes.get(A), 1)

    def test_an_operator_unblock_drops_the_basis(self) -> None:
        self.overturn("j0", "j1", "j2")
        self.desk.enforce()
        self.desk.unblock(A, "reviewed", readmit=True)
        self.assertNotIn(A, self.desk.strike_basis)
        self.assertTrue(self.desk.miners[A].admitted)


class TestACodkeyStrikeIsNotLiftedByAVoid(_VoidLiftRig):
    cold = {A: "owner", B: "owner", C: "owner-c"}  # noqa: RUF012

    def test_a_coldkeys_strike_stays(self) -> None:
        self.overturn("j0", "j1", hk=A)
        self.overturn("j2", hk=B)
        acted = self.desk.enforce()
        self.assertEqual(sorted(x["hotkey"] for x in acted), sorted([A, B]))
        self.assertTrue(all("by coldkey" in x["reason"] for x in acted))
        self.assertEqual(self.desk.strike_basis, {})
        self.desk.void("j0", "x")
        self.desk.void("j2", "x")
        self.assertTrue(self.blocked(A))
        self.assertTrue(self.blocked(B))


class TestTheRoute(_Rig):
    def test_post_operator_void_takes_the_bearer_token(self) -> None:
        self.reject("j1", A)
        server = serve(
            self.desk,
            "127.0.0.1",
            0,
            token=TOKEN,
            validator_hotkey=VALIDATOR.ss58_address,
            verify=btauth.verify,
            close_hour=lambda: None,
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/operator/void"
        body = json.dumps({"job": "j1", "reason": "nothing to build"}).encode()
        req = urllib.request.Request(url, data=body)
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=10)  # noqa: S310
        self.assertEqual(e.exception.code, 401)
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310
            out = json.loads(r.read())
        self.assertEqual((out["job"], [v["hotkey"] for v in out["voided"]]), ("j1", [A]))

    def test_the_operator_cli_sends_it(self) -> None:
        tok = Path(self.tmp.name) / "token"
        tok.write_text(TOKEN)
        tok.chmod(0o600)
        with mock.patch.object(onboarding, "call", return_value=(200, {"ok": True})) as call:
            code = onboarding.main(
                ["--token-file", str(tok), "void", "e2c9eb59a084", "--reason", "no device named"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(
            call.call_args.args[2:],
            (
                "POST",
                "/v1/operator/void",
                {"job": "e2c9eb59a084", "reason": "no device named", "kind": "reject"},
            ),
        )

    def test_the_operator_cli_voids_several_jobs_gate_failures(self) -> None:
        tok = Path(self.tmp.name) / "token"
        tok.write_text(TOKEN)
        tok.chmod(0o600)
        answers = [(200, {"job": "j1"}), (404, {"error": "no gate failure"}), (200, {"job": "j3"})]
        argv = ["--token-file", str(tok), "void", "j1", "j2", "j3", "j1"]
        with (
            mock.patch.object(onboarding, "call", side_effect=answers) as call,
            mock.patch("sys.stderr") as err,
        ):
            code = onboarding.main([*argv, "--kind", "gate", "--reason", "platform's fault"])
        self.assertEqual(code, 1, "one job had nothing to void")
        self.assertEqual(
            [c.args[4] for c in call.call_args_list],
            [{"job": j, "reason": "platform's fault", "kind": "gate"} for j in ("j1", "j2", "j3")],
        )
        printed = json.loads("".join(c.args[0] for c in err.write.call_args_list))
        self.assertEqual(
            [(r["job"], r["status"]) for r in printed], [("j1", 200), ("j2", 404), ("j3", 200)]
        )


if __name__ == "__main__":
    unittest.main()


def _outcome(job: str, hk: str, ended_ms: int, kind: str, lane: str = "production") -> JobOutcome:
    return JobOutcome(
        job=job,
        hotkey=hk,
        ended_ms=ended_ms,
        accepted=kind != "reject",
        deliverable=kind == "pass",
        kind=kind,
        lane=lane,
        device="dev" if lane == "improvement" else "",
    )


class TestOperatorClear(_Rig):
    """The operator clears miners' failures the network caused (``Desk.clear``): their client-lane
    gate failures, timeouts and rejections made void, their failure counters zeroed; passes,
    improvement tries and ``assigned`` untouched."""

    REASON = "calibration phase: failures caused by the subnet, not the miners"

    def seeded(self) -> int:
        now = self.desk.now_ms()
        for job, hk, kind, ago in (
            ("g1", A, "gate", 3),
            ("t1", A, "timeout", 2),
            ("r1", A, "reject", 1),
            ("c1", A, "copy", 1),
            ("p1", A, "pass", 1),
            ("g2", B, "gate", 1),
        ):
            self.ledger.add(_outcome(job, hk, now - ago * HOUR_MS, kind))
        self.ledger.add(_outcome("imp-1", A, now - HOUR_MS, "not_better", lane="improvement"))
        self.desk.assigned[A], self.desk.delivered[A] = 9, 4
        self.desk.rejected[A], self.desk.overturned[A], self.desk.copied[A] = 2, 1, 1
        self.desk.failed[A], self.desk.not_finished[A], self.desk.suspensions[A] = 5, 3, 1
        self.desk.strikes[A] = 1
        self.desk.abuse_seen[A] = {"rejected": 2, "copies": 1}
        self.desk.failed[B] = 1
        return now

    def kinds_void(self, hk: str) -> dict[str, bool]:
        return {o.kind: bool(o.void) for o in self.ledger.outcomes if o.hotkey == hk}

    def test_it_voids_the_networks_failures_and_zeroes_the_counters(self) -> None:
        self.seeded()
        out = self.desk.clear([A], self.REASON)
        (row,) = out["miners"]
        self.assertEqual(sorted(v["kind"] for v in row["voided"]), ["gate", "reject", "timeout"])
        self.assertEqual(
            row["counters_before"],
            {
                "rejected": 2,
                "overturned": 1,
                "copied": 1,
                "failed": 5,
                "not_finished": 3,
                "suspensions": 1,
                "strikes": 1,
            },
        )
        self.assertTrue(row["abuse_seen_cleared"])
        # void: the failures; never the pass, the copy (only by name) or the improvement try
        self.assertEqual(
            self.kinds_void(A),
            {
                "gate": True,
                "timeout": True,
                "reject": True,
                "copy": False,
                "pass": False,
                "not_better": False,
            },
        )
        voided = next(o for o in self.ledger.outcomes if o.job == "g1")
        self.assertEqual((voided.s, voided.w), (0.0, 0.0))
        self.assertEqual(voided.void, f"operator clear: {self.REASON}")
        for name in (
            "rejected",
            "overturned",
            "copied",
            "failed",
            "not_finished",
            "suspensions",
            "strikes",
        ):
            self.assertNotIn(A, getattr(self.desk, name), name)
        self.assertNotIn(A, self.desk.abuse_seen)
        self.assertEqual((self.desk.assigned[A], self.desk.delivered[A]), (9, 4), "kept")
        # another miner is untouched
        self.assertEqual((self.kinds_void(B), self.desk.failed[B]), ({"gate": False}, 1))
        self.assertTrue(any("failures cleared by the operator" in x for x in self.logs))

    def test_the_stats_and_the_rating_no_longer_count_them_and_a_restart_keeps_it(self) -> None:
        self.seeded()
        self.desk.clear([A], self.REASON)
        rated = [o for o in self.ledger.outcomes if o.hotkey == A and o.lane == "production"]
        self.assertEqual(sorted(o.kind for o in rated if not o.void), ["copy", "pass"])
        doc = MinerStats(self.desk).docs([A])["miners"][A]
        for window in ("24h", "lifetime"):
            w = doc["windows"][window]
            self.assertEqual((w["rejected"], w["gate_failed"], w["timeouts"]), (0, 0, 0), window)
        self.restart()
        self.assertTrue(all(self.kinds_void(A)[k] for k in ("gate", "timeout", "reject")))
        self.assertEqual((self.desk.failed.get(A), self.desk.rejected.get(A)), (None, None))
        self.assertEqual(self.desk.assigned[A], 9)

    def test_a_report_publishes_the_voids_and_recomputes_to_the_same_points(self) -> None:
        self.seeded()
        self.desk.clear([A], self.REASON)
        tmp = Path(self.tmp.name) / "reports"
        tmp.mkdir()
        ledger = Ledger(report_dir=tmp)
        for o in self.ledger.outcomes:
            ledger.add(
                JobOutcome(**{k: v for k, v in o.__dict__.items() if k not in ("s", "w", "parts")})
            )
        rep = ledger.report(
            self.desk.now_ms(),
            {A: 1, B: 2},
            owner_hotkey=C,
            admitted=[A, B],
            reachable=[A, B],
            eligible=[A, B],
        )
        rows = {r["job"]: r for r in rep["jobs"]}
        self.assertTrue(rows["g1"]["void"].startswith("operator clear:"))
        self.assertEqual(recompute(rep)["differences"], [])

    def test_only_what_ended_before_and_a_copy_only_by_name(self) -> None:
        now = self.seeded()
        out = self.desk.clear([A], self.REASON, before_ms=now - int(1.5 * HOUR_MS))
        self.assertEqual(sorted(v["job"] for v in out["miners"][0]["voided"]), ["g1", "t1"])
        out = self.desk.clear([A], self.REASON, kinds=["copy"])
        self.assertEqual([v["job"] for v in out["miners"][0]["voided"]], ["c1"])
        self.assertEqual(
            self.desk.clear([A], "twice")["miners"][0]["voided"],
            [{"job": "r1", "kind": "reject", "ended_ms": now - HOUR_MS}],
        )
        self.assertEqual(self.desk.clear([A], "again")["miners"][0]["voided"], [], "twice: nothing")

    def test_it_refuses_what_it_cannot_do(self) -> None:
        for kw, why in (
            ({"hotkeys": [A], "reason": "  "}, "a clear says why"),
            ({"hotkeys": [], "reason": "x"}, "name the hotkeys"),
            ({"hotkeys": [A], "reason": "x", "kinds": ["pass"]}, "kinds are some of"),
            (
                {"hotkeys": [A], "reason": "x", "before_ms": self.desk.now_ms() + 10**6},
                "in the future",
            ),
            ({"hotkeys": [f"h{i}" for i in range(65)], "reason": "x"}, "at most 64"),
        ):
            with self.subTest(why=why), self.assertRaises(DeskError) as e:
                self.desk.clear(kw.pop("hotkeys"), kw.pop("reason"), **kw)
            self.assertIn(why, str(e.exception))

    def test_the_live_counts_of_the_five_calibration_miners(self) -> None:
        """The validator's state of 2 Dec 2026, as the operator read it: in the window 279: 4 gate;
        284: 1 gate + 1 reject; 286: 1 gate; 56: one reject void already; 282: none."""
        now = self.desk.now_ms()
        m56, m279, m282, m284, m286 = "hk56", "hk279", "hk282", "hk284", "hk286"
        for job, hk, kind in (
            *((f"279-g{i}", m279, "gate") for i in range(4)),
            ("284-g", m284, "gate"),
            ("284-r", m284, "reject"),
            ("286-g", m286, "gate"),
            ("56-r", m56, "reject"),
        ):
            self.ledger.add(_outcome(job, hk, now - HOUR_MS, kind))
        self.ledger.void("56-r", "declined")
        for hk, counts in (
            (m279, {"failed": 13, "not_finished": 4}),
            (m284, {"failed": 3, "not_finished": 5, "rejected": 2, "overturned": 1}),
            (m286, {"failed": 6, "not_finished": 3, "suspensions": 1}),
            (m56, {"failed": 4, "not_finished": 3}),
            (m282, {"failed": 7, "not_finished": 9}),
        ):
            for name, n in counts.items():
                getattr(self.desk, name)[hk] = n
        self.desk.abuse_seen[m286] = {"suspensions": 1}
        out = self.desk.clear([m56, m279, m282, m284, m286], self.REASON)
        voided = {r["hotkey"]: len(r["voided"]) for r in out["miners"]}
        self.assertEqual(voided, {m56: 0, m279: 4, m282: 0, m284: 2, m286: 1})
        for name in ("failed", "not_finished", "rejected", "overturned", "suspensions"):
            self.assertEqual(
                set(getattr(self.desk, name)) & {m56, m279, m282, m284, m286}, set(), name
            )
        self.assertNotIn(m286, self.desk.abuse_seen)
        self.assertEqual(
            next(o.void for o in self.ledger.outcomes if o.job == "56-r"),
            "declined",
            "first reason kept",
        )

    def test_the_operator_voids_named_jobs_gate_failures(self) -> None:
        """A failure the platform caused, voided job by job (6 Dec 2026: Watt's storage cap
        counted its own cache and failed granted jobs at build): only those jobs' gate failures,
        client or improvement lane; the miner's other failures and counters stay."""
        now = self.seeded()
        self.ledger.add(_outcome("imp-g", A, now - HOUR_MS, "gate", lane="improvement"))
        why = "storage cap counted Watt's own cache (6 Dec 02:14-09:37 UTC)"
        with self.assertRaises(DeskError) as e:
            self.desk.void("p1", why, "gate")  # a pass is no gate failure
        self.assertEqual(e.exception.status, 404)
        with self.assertRaises(DeskError) as e:
            self.desk.void("g1", why, "timeout")
        self.assertIn("gate failures (gate)", str(e.exception))
        out = self.desk.void("g1", why, "gate")
        self.assertEqual((out["kind"], [v["hotkey"] for v in out["voided"]]), ("gate", [A]))
        self.assertEqual(self.desk.failed[A], 4)  # 5 before
        self.desk.void("imp-g", why, "gate")
        self.assertEqual(self.desk.failed[A], 4, "an improvement try is not in the count")
        self.assertEqual(self.desk.void("g1", "twice", "gate")["already_void"], 1)
        self.assertEqual(self.desk.failed[A], 4, "twice: nothing")
        void = {o.job: o.void for o in self.ledger.outcomes if o.hotkey == A}
        self.assertEqual(void["g1"], f"operator: {why}")
        self.assertEqual(void["imp-g"], f"operator: {why}")
        self.assertEqual((void["t1"], void["r1"], void["p1"]), ("", "", ""))
        g1 = next(o for o in self.ledger.outcomes if o.job == "g1")
        self.assertEqual((g1.s, g1.w, g1.parts["event"]), (0.0, 0.0, "void"))
        self.assertEqual(self.desk.failed[B], 1, "another miner untouched")
        self.assertTrue(any("gate failures voided by the operator" in x for x in self.logs))
        doc = MinerStats(self.desk).docs([A])["miners"][A]
        self.assertEqual(doc["windows"]["lifetime"]["gate_failed"], 4, "the count, less g1")
        self.restart()
        self.assertEqual(
            next(o.void for o in self.ledger.outcomes if o.job == "g1"), f"operator: {why}"
        )
        self.assertEqual(self.desk.failed[A], 4)

    def test_a_gate_void_reaches_the_report_and_recomputes(self) -> None:
        self.seeded()
        self.desk.void("g2", "the platform's fault", "gate")
        tmp = Path(self.tmp.name) / "reports"
        tmp.mkdir()
        ledger = Ledger(report_dir=tmp)
        for o in self.ledger.outcomes:
            ledger.add(
                JobOutcome(**{k: v for k, v in o.__dict__.items() if k not in ("s", "w", "parts")})
            )
        rep = ledger.report(
            self.desk.now_ms(),
            {A: 1, B: 2},
            owner_hotkey=C,
            admitted=[A, B],
            reachable=[A, B],
            eligible=[A, B],
        )
        rows = {r["job"]: r for r in rep["jobs"]}
        self.assertEqual(rows["g2"]["void"], "operator: the platform's fault")
        self.assertEqual(rows["g1"]["void"], "")
        self.assertEqual(recompute(rep)["differences"], [])

    def test_post_operator_clear_takes_the_bearer_token(self) -> None:
        self.seeded()
        server = serve(
            self.desk,
            "127.0.0.1",
            0,
            token=TOKEN,
            validator_hotkey=VALIDATOR.ss58_address,
            verify=btauth.verify,
            close_hour=lambda: None,
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/operator/clear"

        def post(body: dict[str, Any], token: str | None = TOKEN) -> tuple[int, dict[str, Any]]:
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read() or b"{}")

        self.assertEqual(post({"hotkeys": [A], "reason": "x"}, token=None)[0], 401)
        self.assertEqual(post({"hotkeys": A, "reason": "x"})[0], 400)
        self.assertEqual(post({"hotkeys": [A], "reason": "x", "before_ms": "soon"})[0], 400)
        status, out = post({"hotkeys": [A], "reason": self.REASON})
        self.assertEqual(status, 200, out)
        self.assertEqual(
            sorted(v["kind"] for v in out["miners"][0]["voided"]), ["gate", "reject", "timeout"]
        )


class TestExcludeSignal(_Rig):
    """The platform excludes a job that ran on a release the operator withdrew for a fault (the
    ``exclude`` signal): every outcome of it, recorded or still to come, is void, published with the
    release and the reason; the job counts for nobody."""

    BODY = {"kind": "exclude", "release": "rel-7", "reason": "the checker passed broken parts"}  # noqa: RUF012
    VOID = "excluded: release rel-7: the checker passed broken parts"

    def seeded(self) -> int:
        now = self.desk.now_ms()
        self.ledger.add(_outcome("x1", B, now - 2 * HOUR_MS, "gate"))
        self.ledger.add(_outcome("x1", A, now - HOUR_MS, "pass"))
        self.ledger.add(_outcome("k1", A, now - HOUR_MS, "pass"))
        return now

    def void_of(self, job: str) -> dict[str, str]:
        return {o.hotkey: o.void for o in self.ledger.outcomes if o.job == job}

    def test_it_voids_every_recorded_outcome_and_the_standing_ignores_the_job(self) -> None:
        now = self.seeded()
        self.assertEqual(self.ledger.weights(now)[A], 1.0)
        out = self.desk.signal("x1", self.BODY)
        self.assertEqual(out, {"job": "x1", "excluded": True, "voided": 2})
        self.assertEqual(self.void_of("x1"), {A: self.VOID, B: self.VOID})
        self.assertEqual(self.void_of("k1"), {A: ""}, "another job untouched")
        x1 = next(o for o in self.ledger.outcomes if o.job == "x1" and o.hotkey == A)
        self.assertEqual((x1.s, x1.w, x1.parts["event"], x1.void_ms), (0.0, 0.0, "void", now))
        self.assertEqual(self.ledger.weights(now)[A], 0.5, "only k1's delivery")
        self.assertEqual(self.ledger.ratings(now), {A: 0.05}, "k1 alone; B has no rated job")
        self.assertTrue(any('"event":"excluded"' in x for x in self.logs))

    def test_twice_changes_nothing(self) -> None:
        now = self.seeded()
        self.desk.signal("x1", self.BODY)
        self.clock.t += 60
        again = self.desk.signal("x1", {**self.BODY, "release": "rel-8", "reason": "other"})
        self.assertEqual(again["voided"], 0)
        self.assertEqual(self.void_of("x1"), {A: self.VOID, B: self.VOID}, "the first reason stays")
        self.assertEqual({o.void_ms for o in self.ledger.outcomes if o.job == "x1"}, {now})

    def test_an_outcome_after_the_exclude_is_void_even_for_a_job_not_yet_known(self) -> None:
        now = self.desk.now_ms()
        self.assertEqual(self.desk.signal("later", self.BODY)["voided"], 0)
        self.restart()  # remembered across a restart
        self.ledger.add(_outcome("later", C, now + HOUR_MS, "pass"))
        (o,) = [o for o in self.ledger.outcomes if o.job == "later"]
        self.assertEqual((o.void, o.void_ms, o.s, o.w), (self.VOID, o.ended_ms, 0.0, 0.0))
        self.assertNotIn(C, self.ledger.weights(now + 2 * HOUR_MS))
        self.ledger.add(_outcome("other", C, now + HOUR_MS, "pass"))
        self.assertEqual(self.void_of("other"), {C: ""})

    def test_the_report_publishes_the_release_and_reason_and_recomputes(self) -> None:
        self.seeded()
        self.desk.signal("x1", self.BODY)
        tmp = Path(self.tmp.name) / "reports"
        tmp.mkdir()
        ledger = Ledger(report_dir=tmp)
        for o in self.ledger.outcomes:
            ledger.add(
                JobOutcome(**{k: v for k, v in o.__dict__.items() if k not in ("s", "w", "parts")})
            )
        rep = ledger.report(
            self.desk.now_ms(),
            {A: 1, B: 2},
            owner_hotkey=C,
            admitted=[A, B],
            reachable=[A, B],
            eligible=[A, B],
        )
        rows = [r for r in rep["jobs"] if r["job"] == "x1"]
        self.assertEqual({r["void"] for r in rows}, {self.VOID})
        self.assertEqual(recompute(rep)["differences"], [])

    def test_a_bad_exclude_is_refused_and_the_other_kinds_are_unchanged(self) -> None:
        self.seeded()
        with self.assertRaises(DeskError) as e:
            self.desk.signal("x1", {"kind": "exclude", "reason": "no release"})
        self.assertEqual(e.exception.status, 400)
        with self.assertRaises(DeskError) as e:
            self.desk.signal("x1", {"kind": "nonsense"})
        self.assertEqual(e.exception.status, 400)
        self.assertEqual(self.void_of("x1"), {A: "", B: ""})
        self.desk.signal("k1", {"kind": "stars", "stars": 5})
        self.assertEqual(next(o.s for o in self.ledger.outcomes if o.job == "k1"), 1.0)
        self.assertEqual(
            self.desk.signal("k1", {"kind": "forget"}), {"job": "k1", "forgotten": True}
        )

    def gate_fail(self, job: str, hk: str) -> None:
        w = self.take(job, hk)
        self.desk.accept(hk, job)
        self.p.work(w["workspace"], GOOD, deliverable=False)
        self.desk.submit(hk, job, w["workspace"], "sha256:x")
        self.assertTrue(self.desk.wait_idle())

    def test_the_counts_lose_a_recorded_job_once_and_no_strike_follows(self) -> None:
        self.desk.abuse = AbusePolicy(rejections_min=2, rejection_ratio=0.0, overturned=0)
        self.gate_fail("g0", B)
        self.reject("k0", A)
        self.deliver("k0", C)  # A's rejection overturned
        self.reject("k1", A)  # still open
        now = self.desk.now_ms()
        self.ledger.add(_outcome("c0", B, now, "copy"))
        self.desk.copied[B] = 1
        before = (self.desk.rejected[A], self.desk.overturned[A], self.desk.failed[B])
        self.assertEqual(before, (2, 1, 1))
        for _ in range(2):  # twice: lowered once
            for job in ("k0", "k1", "g0", "c0"):
                self.desk.signal(job, self.BODY)
            self.assertEqual(
                (self.desk.rejected[A], self.desk.overturned[A]),
                (0, 0),
            )
            self.assertNotIn(B, self.desk.failed)
            self.assertNotIn(B, self.desk.copied)
            self.assertEqual(self.desk.delivered[C], 1, "a delivery stays, as an operator void")
        self.assertEqual(self.desk.enforce(), [])
        self.restart()
        self.assertEqual((self.desk.rejected[A], self.desk.overturned[A]), (0, 0))

    def test_an_attempt_after_the_exclude_adds_to_no_count(self) -> None:
        self.desk.abuse = AbusePolicy(rejections_min=2, rejection_ratio=0.0, overturned=0)
        for job in ("k0", "k1", "g0"):
            self.desk.signal(job, self.BODY)  # before the validator knows the jobs
        self.gate_fail("g0", B)
        self.reject("k0", A)
        self.deliver("k0", C)
        self.reject("k1", A)
        self.deliver("k1", C)
        self.assertEqual(self.desk.rejected.get(A, 0), 0)
        self.assertEqual(self.desk.overturned.get(A, 0), 0)
        self.assertEqual(self.desk.failed.get(B, 0), 0)
        self.assertEqual(self.desk.delivered[C], 2)
        kinds = {o.kind for j in ("k0", "k1", "g0") for o in self.of(j)}
        self.assertEqual(kinds, {"reject", "pass", "gate"})
        self.assertTrue(all(o.void == self.VOID for j in ("k0", "k1", "g0") for o in self.of(j)))
        self.desk._tally(self.desk.copied, B, "k0")  # the copy check's count, the same call
        self.assertNotIn(B, self.desk.copied)
        self.assertEqual(self.desk.enforce(), [])
        # the same attempts on jobs not excluded: counted, and struck
        self.reject("m0", A)
        self.deliver("m0", C)
        self.reject("m1", A)
        self.assertEqual((self.desk.rejected[A], self.desk.overturned[A]), (2, 1))
        self.assertEqual([x["hotkey"] for x in self.desk.enforce()], [A])
