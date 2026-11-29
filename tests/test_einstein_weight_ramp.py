"""The weight ramp (DESIGN.md section 14, "The weight ramp"): once the lanes open under the launch
rule, every hourly vector is ``(1 - p) * E + p * F`` -- E equal among the launch cohort frozen at
the opening, F the formula -- with ``p`` going from 0 to 1 over the ramp's days. Its cohort, its
start and length are saved; the report publishes it and recompute follows it."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import bittensor.http_auth as btauth
from bittensor.sp_core import Keypair

from cadmind_einstein import daemon, onboarding
from cadmind_einstein.desk import Desk, DeskError
from cadmind_einstein.scoring import (
    HOUR_MS,
    RAMP_DAYS,
    Ledger,
    ramp_p,
    ramp_record,
    ramped,
    recompute,
    report_bytes,
)
from cadmind_einstein.service import serve
from cadmind_einstein.stats import MinerStats
from cadmind_einstein.store import Store
from tests.test_einstein import VALIDATOR, Clock, FakePlatform
from tests.test_einstein_points import DAY, NOW, OWNER, production, sig

COHORT = [
    Keypair.create_from_uri(u).ss58_address
    for u in ("//Alice", "//Bob", "//Charlie", "//Dave", "//Eve")
]
A, B, C, D, E = COHORT
N = Keypair.create_from_uri("//Ferdie").ss58_address  # admitted after the opening
ALL = [*COHORT, N]
UIDS = {hk: i + 1 for i, hk in enumerate(ALL)}
TOKEN = "t-ramp"  # noqa: S105 -- a test's token


def shares(vec: dict[str, float]) -> dict[str, float]:
    total = sum(vec.values())
    return {h: v / total for h, v in vec.items()}


class TestTheBlend(unittest.TestCase):
    """:func:`ramp_p` and :func:`ramped` alone."""

    def test_p_is_0_at_the_start_half_at_7_days_and_1_at_14(self) -> None:
        self.assertEqual(ramp_p(NOW, NOW, 14), 0.0)
        self.assertEqual(ramp_p(NOW + 7 * DAY, NOW, 14), 0.5)
        self.assertEqual(ramp_p(NOW + 14 * DAY, NOW, 14), 1.0)
        self.assertEqual(ramp_p(NOW + 20 * DAY, NOW, 14), 1.0)
        self.assertEqual(ramp_p(NOW - DAY, NOW, 14), 0.0)  # a clock behind the start
        self.assertEqual(ramp_p(NOW, NOW, 0), 1.0)  # 0 days: the formula at once
        self.assertEqual(RAMP_DAYS, 14.0)

    def test_the_record_is_none_when_not_ramping(self) -> None:
        r = {"from_ms": NOW, "days": 14, "cohort": [B, A]}
        got = ramp_record(r, NOW + DAY, lanes_open=True, hold=False)
        self.assertEqual(got, {"from_ms": NOW, "days": 14.0, "p": 1 / 14, "cohort": sorted([A, B])})
        self.assertIsNone(ramp_record(r, NOW + 14 * DAY, lanes_open=True, hold=False))
        self.assertIsNone(ramp_record(r, NOW, lanes_open=False, hold=False))  # lanes closed
        self.assertIsNone(ramp_record(r, NOW, lanes_open=True, hold=True))
        self.assertIsNone(ramp_record({**r, "days": 0}, NOW, lanes_open=True, hold=False))
        self.assertIsNone(ramp_record(None, NOW, lanes_open=True, hold=False))

    def blend(self, formula: dict[str, int], p: float, **more: Any) -> Any:
        args: dict[str, Any] = {
            "cohort": COHORT,
            "owner_hotkey": OWNER,
            "admitted": ALL,
            "reachable": ALL,
            **more,
        }
        vec = sorted((UIDS[h], v) for h, v in formula.items())
        return ramped(vec, "history", UIDS, p=p, **args)

    def test_a_newcomer_gets_only_p_times_its_formula_share(self) -> None:
        f = {A: 65_535, N: 65_535}  # the formula: half to A, half to the newcomer
        vec, rule, equal, formula = self.blend(f, 0.25)
        self.assertEqual(equal, dict.fromkeys(sorted(COHORT), 0.2))
        self.assertEqual(formula, {A: 0.5, N: 0.5})
        by = shares({h: dict(vec)[UIDS[h]] for h in ALL if UIDS[h] in dict(vec)})
        self.assertAlmostEqual(by[N], 0.25 * 0.5, places=4)
        self.assertAlmostEqual(by[A], 0.75 * 0.2 + 0.25 * 0.5, places=4)
        self.assertAlmostEqual(by[B], 0.75 * 0.2, places=4)
        self.assertTrue(rule.startswith("ramp at 25.0%: equal among the launch cohort"))
        # at p 0 the newcomer is not in the vector at all
        vec, *_ = self.blend(f, 0.0)
        self.assertEqual(sorted(u for u, _ in vec), sorted(UIDS[h] for h in COHORT))

    def test_a_member_that_drops_out_loses_its_share_and_the_others_split_it(self) -> None:
        f = {A: 65_535}
        _, _, equal, _ = self.blend(f, 0.5, admitted=[A, C, D, E, N])  # B no longer admitted
        self.assertEqual(equal, dict.fromkeys(sorted([A, C, D, E]), 0.25))
        _, _, equal, _ = self.blend(f, 0.5, reachable=[A, B, N])  # C, D, E not seen in 24 h
        self.assertEqual(equal, {A: 0.5, B: 0.5})
        _, _, equal, _ = self.blend(f, 0.5, cohort=[*COHORT, OWNER])  # never the owner
        self.assertNotIn(OWNER, equal)

    def test_the_formula_weighting_nobody_leaves_the_equal_part(self) -> None:
        vec, rule, _, formula = self.blend({}, 0.5)
        self.assertEqual(vec, sorted((UIDS[h], 65_535) for h in COHORT))
        self.assertEqual(formula, {})
        self.assertIn("nobody by the formula", rule)
        # the formula only sending the last vector again (itself a blend) counts as nobody
        kept = sorted((UIDS[h], 65_535) for h in (A, N))
        vec, rule, _, formula = ramped(
            kept,
            "kept: the last non-empty vector, sent again (never empty)",
            UIDS,
            p=0.5,
            cohort=COHORT,
            owner_hotkey=OWNER,
            admitted=ALL,
            reachable=ALL,
        )
        self.assertEqual((formula, vec), ({}, sorted((UIDS[h], 65_535) for h in COHORT)))

    def test_no_cohort_member_reachable_leaves_the_formula(self) -> None:
        vec, rule, equal, _ = self.blend({N: 65_535}, 0.1, reachable=[N])
        self.assertEqual((vec, equal), ([(UIDS[N], 65_535)], {}))
        self.assertIn("no launch cohort member reachable", rule)


class RampDesk(unittest.TestCase):
    """Five admitted miners under the launch rule; the newcomer N is approved and keyed after the
    lanes open. The formula: A and N earn, the others do not."""

    def setUp(self) -> None:
        self.clock = Clock()
        self.clock.t = NOW / 1000
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "state.sqlite"
        self.p = FakePlatform()
        self.said: list[str] = []
        self.desk = self.make()
        for hk in COHORT:
            self.key(hk)
            self.desk.miners[hk].admitted = True
        self.desk.set_launch_equal(True)

    def make(self) -> Desk:
        return Desk(
            self.p,
            Ledger(),
            registered=lambda: ALL,
            clock=self.clock,
            key_approval="manual",
            store=Store(self.path),
            log=self.said.append,
        )

    def key(self, hk: str) -> None:
        self.desk.agent_key(hk)
        self.desk.approve(hk)
        self.desk.agent_key(hk)

    def tearDown(self) -> None:
        self.desk.stop()
        self.tmp.cleanup()

    def at(self, days: float) -> int:
        self.clock.t = (NOW + days * DAY) / 1000
        return self.desk.now_ms()

    def earn(self, now: int) -> None:
        """A downloaded delivery for A and for N an hour before ``now`` (weight 1 each)."""
        for hk in (A, N):
            job = f"{hk[:6]}-{now}"
            if self.desk.ledger.find(job) is None:
                self.desk.ledger.add(production(job, hk, now - HOUR_MS, sig("download", now - 60)))

    def report(self, reachable: list[str] | None = None) -> dict[str, Any]:
        now = self.desk.now_ms()
        rep = self.desk.ledger.report(
            now,
            UIDS,
            owner_hotkey=OWNER,
            admitted=self.desk.weighted(),
            reachable=ALL if reachable is None else reachable,
            launch_equal=self.desk.launch_equal,
            lanes_open=self.desk.lanes_open,
            eligible=self.desk.eligible(),
            proven=self.desk.proven(),
            ramp=self.desk.ramp_for_report(),
        )
        published = json.loads(report_bytes({k: v for k, v in rep.items() if k != "sha256"}))
        again = recompute(published)
        self.assertTrue(again["matches_published"], again)
        self.assertEqual(again["differences"], [])
        return published

    def open(self) -> None:
        self.desk.set_lanes_open(True, by="a test")
        self.key(N)


class TestTheDesk(RampDesk):
    def test_opening_under_the_launch_rule_freezes_the_cohort(self) -> None:
        self.desk.miners[E].last_seen_ms = NOW - 2 * DAY  # E not reachable at the opening
        self.open()
        self.assertEqual(self.desk.ramp_cohort, sorted([A, B, C, D]))
        self.assertEqual((self.desk.ramp_from_ms, self.desk.ramp_days), (NOW, 14.0))
        self.assertTrue(any("weight ramp started: 4 launch cohort" in x for x in self.said))
        self.assertNotIn(N, self.desk.ramp_cohort)
        self.assertIn(N, self.desk.weighted())
        got = self.desk.weight_ramp()
        self.assertEqual(
            got,
            {
                "days": 14.0,
                "from_ms": NOW,
                "ended_ms": None,
                "cohort": sorted([A, B, C, D]),
                "p": 0.0,
                "ramping": True,
                "lanes_open": True,
            },
        )

    def test_the_vector_at_day_0_1_7_and_14(self) -> None:
        self.open()
        seen: dict[float, dict[str, float]] = {}
        for day in (0, 1, 7, 14):
            now = self.at(day)
            self.earn(now)
            rep = self.report()
            seen[day] = shares(rep["vector_by_hotkey"])
            if day == 14:
                self.assertIsNone(rep["ramp"])
                self.assertEqual(rep["rule"], "history")
                continue
            p = day / 14
            self.assertEqual(rep["ramp"]["p"], p)
            self.assertEqual(rep["ramp"]["cohort"], sorted(COHORT))
            self.assertEqual(rep["ramp"]["equal"], dict.fromkeys(sorted(COHORT), 0.2))
            self.assertEqual(rep["ramp"]["formula"], {A: 0.5, N: 0.5})
            self.assertTrue(rep["rule"].startswith("ramp at"))
        # day 0: equal among the cohort, the newcomer nothing
        self.assertEqual(set(seen[0]), set(COHORT))
        for h in COHORT:
            self.assertAlmostEqual(seen[0][h], 0.2, places=4)
        # day 7: halfway; the newcomer has half its formula share
        self.assertAlmostEqual(seen[7][N], 0.25, places=4)
        self.assertAlmostEqual(seen[7][A], 0.35, places=4)
        self.assertAlmostEqual(seen[7][B], 0.1, places=4)
        self.assertAlmostEqual(seen[1][N], 0.5 / 14, places=4)
        # day 14: the formula alone
        self.assertEqual(seen[14], {A: 0.5, N: 0.5})

    def test_a_member_dropping_out(self) -> None:
        self.open()
        self.at(2)
        self.earn(self.desk.now_ms())
        self.desk.revoke(B, "a test")
        rep = self.report(reachable=[A, C, D, N])  # and E not seen in 24 hours
        self.assertEqual(rep["ramp"]["equal"], dict.fromkeys(sorted([A, C, D]), 1 / 3))
        self.assertNotIn(B, rep["vector_by_hotkey"])
        self.assertNotIn(E, rep["vector_by_hotkey"])
        self.assertAlmostEqual(sum(rep["ramp"]["equal"].values()), 1.0)  # never burned

    def test_the_formula_weighting_nobody_by_points_still_ramps_its_fallback(self) -> None:
        self.open()
        self.at(7)
        rep = self.report()  # nobody has points: the formula is genesis' fallback over all
        self.assertTrue(rep["ramp"]["formula"])
        self.assertIn("genesis", rep["rule"])
        self.assertAlmostEqual(sum(shares(rep["vector_by_hotkey"]).values()), 1.0)

    def test_a_ramp_of_0_days_is_the_formula_at_once(self) -> None:
        self.desk.set_weight_ramp(days=0)
        self.open()
        self.earn(self.desk.now_ms())
        rep = self.report()
        self.assertIsNone(rep["ramp"])
        self.assertEqual(
            (rep["rule"], shares(rep["vector_by_hotkey"])), ("history", {A: 0.5, N: 0.5})
        )

    def test_lanes_opened_without_the_launch_rule_start_no_ramp(self) -> None:
        self.desk.set_launch_equal(False)
        self.open()
        self.assertIsNone(self.desk.ramp_from_ms)
        self.earn(self.desk.now_ms())
        self.assertIsNone(self.report()["ramp"])

    def test_it_is_kept_across_a_restart(self) -> None:
        self.desk.set_weight_ramp(days=10)
        self.open()
        self.at(5)
        self.desk.stop()
        self.desk = self.make()
        self.assertEqual(
            (self.desk.ramp_days, self.desk.ramp_from_ms, self.desk.ramp_cohort),
            (10.0, NOW, sorted(COHORT)),
        )
        self.assertTrue(self.desk.ramp_saved)
        self.assertEqual(daemon.apply_ramp_flag(self.desk, None), "saved")
        self.earn(self.desk.now_ms())
        self.assertEqual(self.report()["ramp"]["p"], 0.5)
        self.assertEqual(daemon.apply_ramp_flag(self.desk, 20), "flag")
        self.assertEqual(self.desk.weight_ramp()["p"], 0.25)  # the start is kept
        self.desk.stop()
        self.desk = self.make()
        self.assertEqual(self.desk.ramp_days, 20.0)
        with self.assertRaises(SystemExit):
            daemon.apply_ramp_flag(self.desk, -1)

    def test_a_fresh_state_has_the_default(self) -> None:
        self.desk.stop()
        self.path = Path(self.tmp.name) / "other.sqlite"
        self.desk = self.make()
        self.assertEqual((self.desk.ramp_days, self.desk.ramp_saved), (14.0, False))
        self.assertEqual(daemon.apply_ramp_flag(self.desk, None), "default")
        self.assertIsNone(daemon.parser().parse_args(self.argv()).weight_ramp_days)
        a = daemon.parser().parse_args(self.argv("--weight-ramp-days", "3.5"))
        self.assertEqual(a.weight_ramp_days, 3.5)

    @staticmethod
    def argv(*more: str) -> list[str]:
        need = {a.dest: a.option_strings[0] for a in daemon.parser()._actions if a.required}
        out: list[str] = []
        for flag in need.values():
            out += [flag, "x"]
        return [*out, *more]

    def test_closing_and_reopening_keeps_the_ramp_unless_restarted(self) -> None:
        self.open()
        self.at(3)
        self.earn(self.desk.now_ms())
        self.desk.set_lanes_open(False)
        rep = self.report()
        self.assertIsNone(rep["ramp"])  # lanes closed: as today
        self.assertEqual(rep["rule"], "history")
        self.desk.set_launch_equal(True)
        self.at(4)
        self.desk.set_lanes_open(True)
        self.assertEqual(self.desk.ramp_from_ms, NOW)  # not restarted
        self.earn(self.desk.now_ms())
        self.assertEqual(self.report()["ramp"]["p"], 4 / 14)
        with self.assertRaises(DeskError) as e:
            self.desk.set_weight_ramp(restart=True)
        self.assertEqual((e.exception.status, e.exception.code), (409, "lanes_open"))
        # the operator restarts it while the lanes are closed: the next opening starts afresh
        self.desk.set_lanes_open(False)
        self.desk.revoke(E, "a test")
        out = self.desk.set_weight_ramp(restart=True)
        self.assertEqual((out["from_ms"], out["cohort"], out["p"]), (None, [], None))
        self.desk.set_launch_equal(True)
        self.at(5)
        self.desk.set_lanes_open(True)
        self.assertEqual(self.desk.ramp_from_ms, NOW + 5 * DAY)
        # the launch rule's set then: N never passed an entry test, E was revoked
        self.assertEqual(self.desk.ramp_cohort, sorted([A, B, C, D]))

    def test_the_operator_ends_it(self) -> None:
        with self.assertRaises(DeskError) as e:
            self.desk.set_weight_ramp(end=True)
        self.assertEqual(e.exception.code, "no_ramp")
        self.open()
        self.at(2)
        self.earn(self.desk.now_ms())
        out = self.desk.set_weight_ramp(end=True)
        self.assertEqual((out["ended_ms"], out["p"], out["ramping"]), (NOW + 2 * DAY, 1.0, False))
        rep = self.report()
        self.assertIsNone(rep["ramp"])
        self.assertEqual(rep["rule"], "history")
        for bad in (-1, 366, float("nan")):
            with self.assertRaises(DeskError):
                self.desk.set_weight_ramp(days=bad)

    def test_recompute_finds_a_forged_ramp(self) -> None:
        self.open()
        self.at(7)
        self.earn(self.desk.now_ms())
        rep = self.report()
        forged = json.loads(json.dumps(rep))
        forged["ramp"]["cohort"] = [A]
        self.assertFalse(recompute(forged)["matches_published"])
        forged = json.loads(json.dumps(rep))
        forged["ramp"]["p"] = 0.9
        self.assertTrue(any(d.get("ramp") == "p" for d in recompute(forged)["differences"]))
        # a report of before the ramp (no ``ramp``) is recomputed without one
        old = json.loads(json.dumps(rep))
        del old["ramp"]
        self.assertFalse(recompute(old)["matches_published"])

    def test_the_public_board_shows_the_ramp_and_never_its_cohort(self) -> None:
        self.open()
        self.at(3)
        self.earn(self.desk.now_ms())
        self.report()
        out = MinerStats(
            self.desk, uids=lambda: UIDS, current=lambda: self.desk.ledger.current
        ).network()
        self.assertEqual(out["ramp"], {"from_ms": NOW, "days": 14.0, "p": 3 / 14})


class TestOverHttp(unittest.TestCase):
    def setUp(self) -> None:
        self.desk = Desk(FakePlatform(), Ledger(), registered=lambda: [A, B])
        self.server = serve(
            self.desk,
            "127.0.0.1",
            0,
            token=TOKEN,
            validator_hotkey=VALIDATOR.ss58_address,
            verify=btauth.verify,
            close_hour=lambda: None,
            signer=VALIDATOR,
        )
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.tmp = tempfile.TemporaryDirectory()
        self.token_file = Path(self.tmp.name) / "token"
        self.token_file.write_text(TOKEN + "\n")
        os.chmod(self.token_file, 0o600)  # noqa: PTH101

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.desk.stop()
        self.tmp.cleanup()

    def call(self, method: str, path: str, body: Any = None, token: str = TOKEN) -> tuple[int, Any]:
        req = urllib.request.Request(  # noqa: S310 -- a local test server
            self.base + path,
            data=None if body is None else json.dumps(body).encode(),
            method=method,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def op(self, *args: str) -> tuple[int, dict[str, Any]]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = onboarding.main(
                ["--validator", self.base, "--token-file", str(self.token_file), *args]
            )
        return code, json.loads(out.getvalue() or err.getvalue())

    def test_the_operator_route(self) -> None:
        code, out = self.call("GET", "/v1/operator/weight_ramp")
        self.assertEqual(
            (code, out["days"], out["from_ms"], out["ramping"]), (200, 14.0, None, False)
        )
        self.assertEqual(self.call("GET", "/v1/operator/weight_ramp", token="wrong")[0], 401)  # noqa: S106
        self.assertEqual(self.call("POST", "/v1/operator/weight_ramp", {"days": "7"})[0], 400)
        self.assertEqual(self.call("POST", "/v1/operator/weight_ramp", {"days": True})[0], 400)
        self.assertEqual(self.call("POST", "/v1/operator/weight_ramp", {"days": -2})[0], 400)
        self.assertEqual(self.call("POST", "/v1/operator/weight_ramp", {"end": "yes"})[0], 400)
        code, out = self.call("POST", "/v1/operator/weight_ramp", {"days": 7})
        self.assertEqual((code, out["days"]), (200, 7.0))
        code, out = self.call("POST", "/v1/operator/weight_ramp", {"end": True})
        self.assertEqual((code, out["code"]), (409, "no_ramp"))
        self.assertEqual(self.call("POST", "/v1/operator/weight_ramp", {"restart": True})[0], 200)

    def test_the_operator_command(self) -> None:
        self.assertEqual(self.op("weight-ramp")[1]["days"], 14.0)
        code, out = self.op("weight-ramp", "--days", "21")
        self.assertEqual((code, out["days"]), (0, 21.0))
        self.assertEqual(self.op("weight-ramp", "--end")[0], 1)
        self.assertEqual(self.op("weight-ramp", "--restart")[0], 0)


if __name__ == "__main__":
    unittest.main()
