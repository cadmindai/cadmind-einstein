"""Points by size (DESIGN.md section 5): a client delivery's weight points are its outcome times
its size, from Watt's counts on the validator's own gate run; a calibration brief's builds share
the median; a revision and a delivery without counts are size 1; the rating, the record and the
average stay on the outcome; reports publish the size and recompute it; the rule is off until its
start."""

from __future__ import annotations

import json
import random
import tempfile
import unittest
from pathlib import Path
from typing import Any

from cadmind_einstein.daemon import apply_size_flag, size_from_ms
from cadmind_einstein.desk import Desk, Job, calibration_brief, is_revision
from cadmind_einstein.scoring import (
    HOUR_MS,
    SIZE,
    JobOutcome,
    Ledger,
    average,
    changes_of,
    rating,
    recompute,
    record,
    size_of,
)
from cadmind_einstein.size import block_counts, run_counts
from cadmind_einstein.store import Store
from tests.test_einstein import GOOD, A, B, Clock, FakePlatform, wait_state

H1 = "5" + "A" * 47
H2 = "5" + "B" * 47
DAY = 24 * HOUR_MS
NOW = 400 * DAY
START = NOW - 6 * DAY


def block(
    musts: int,
    parts: int,
    bought: int,
    *,
    version: int = 1,
    s: int | None = None,
    digest: str = "d1",
) -> dict:
    total = musts + parts + bought if s is None else s
    return {
        "digest": digest,
        "version": version,
        "musts": musts,
        "parts": parts,
        "bought": bought,
        "S": total,
        "counted": {"musts": [], "parts": [], "bought": []},
        "left_out": {},
    }


def counts(s: int) -> dict[str, int]:
    """Size counts whose S is ``s`` (all musts: only the sum is read)."""
    return {"version": 1, "musts": s, "parts": 0, "bought": 0, "S": s}


def delivered(job: str, hk: str, ended_ms: int, **facts: Any) -> JobOutcome:
    return JobOutcome(job=job, hotkey=hk, ended_ms=ended_ms, deliverable=True, kind="pass", **facts)


class TestFormula(unittest.TestCase):
    def test_size_is_clamped_s_over_8_to_the_0_8(self) -> None:
        self.assertEqual(size_of(8), 1.0)
        self.assertEqual(size_of(3), 1.0)  # the floor: a small job earns what it does today
        self.assertAlmostEqual(size_of(16), 2**0.8, places=6)
        self.assertAlmostEqual(size_of(14), (14 / 8) ** 0.8, places=6)
        self.assertEqual(size_of(46), 4.0)  # the cap
        self.assertEqual(size_of(1000), 4.0)
        self.assertEqual(size_of(None), 1.0)
        self.assertEqual(size_of(0), 1.0)
        self.assertEqual(size_of("x"), 1.0)  # type: ignore[arg-type]
        # a report's own constants are what recompute reads
        self.assertEqual(size_of(16, {**SIZE, "exponent": 1.0}), 2.0)


class TestReader(unittest.TestCase):
    def test_the_block_of_the_gate_runs_answer_at_the_gated_digest(self) -> None:
        data = {"files": [], "guard": {"digest": "d1"}, "size": block(8, 3, 2)}
        got = run_counts(data, "d1")
        self.assertEqual(got, {"version": 1, "musts": 8, "parts": 3, "bought": 2, "S": 13})
        # a files-only run (no guard of its own) reads the same: the block names its digest
        self.assertEqual(run_counts({"size": block(8, 3, 2)}, "d1"), got)

    def test_anything_else_is_no_counts(self) -> None:
        def read(data: Any, digest: str = "d1") -> dict[str, int]:
            return run_counts(data, digest)

        self.assertEqual(read({"size": block(8, 3, 2, digest="d2")}), {})  # another digest
        unstamped = {k: v for k, v in block(8, 3, 2).items() if k != "digest"}
        self.assertEqual(read({"size": unstamped}), {})  # no digest in the block
        self.assertEqual(read({"size": {**block(8, 3, 2), "digest": ""}}), {})
        # a digest beside the block is not the block's
        self.assertEqual(read({"digest": "d1", "guard": {"digest": "d1"}, "size": unstamped}), {})
        self.assertEqual(read({"size": block(8, 3, 2)}, digest=""), {})
        self.assertEqual(read({"files": []}), {})  # an older Watt: no block
        self.assertEqual(read({"size": block(8, 3, 2, version=2)}), {})
        self.assertEqual(read({"size": block(8, 3, 2, s=40)}), {})  # not the sum
        self.assertEqual(read({"size": {**block(8, 3, 2), "parts": -1}}), {})
        self.assertEqual(read({"size": {**block(8, 3, 2), "parts": 2.5}}), {})
        self.assertEqual(read({"size": {**block(8, 3, 2), "musts": True}}), {})
        self.assertEqual(read({"size": {**block(8, 3, 2), "version": True}}), {})
        self.assertEqual(read({"size": "big"}), {})
        self.assertEqual(read(["not", "an", "answer"]), {})
        self.assertEqual(read(None), {})
        self.assertEqual(block_counts(block(8, 3, 2), {**SIZE, "watt_versions": [2]}), {})


class TestLedger(unittest.TestCase):
    def ledger(self) -> Ledger:
        led = Ledger()
        led.set_size_from(START)
        return led

    def test_off_by_default_and_before_the_start(self) -> None:
        led = Ledger()
        o = delivered("j1", H1, NOW, size_counts=counts(16))
        led.add(o)
        self.assertEqual((o.size, o.w, o.size_basis), (1.0, 0.5, {}))
        led.set_size_from(NOW + 1)  # ended before the start
        self.assertEqual((o.size, o.w), (1.0, 0.5))
        self.assertEqual(led.set_size_from(NOW), 1)
        self.assertAlmostEqual(o.size, 2**0.8, places=6)
        self.assertAlmostEqual(o.w, round(0.5 * 2**0.8, 6), places=5)
        self.assertEqual(led.set_size_from(0), 1)
        self.assertEqual((o.size, o.w), (1.0, 0.5))

    def test_weight_points_scale_and_the_rating_record_and_average_do_not(self) -> None:
        led = self.ledger()
        big = delivered("j1", H1, NOW - DAY, size_counts=counts(32))
        small = delivered("j2", H2, NOW - DAY, size_counts=counts(6))
        led.add(big)
        led.add(small)
        self.assertEqual(big.size_basis, {"rule": "own", "S": 32})
        self.assertAlmostEqual(big.size, 4**0.8, places=6)
        self.assertEqual((big.s, small.s, small.w), (0.5, 0.5, 0.5))
        self.assertAlmostEqual(big.w, round(0.5 * 4**0.8, 6), places=5)
        jobs = [big, small]
        self.assertEqual(rating(jobs, NOW)[H1], rating(jobs, NOW)[H2])
        self.assertEqual(record(jobs, NOW)[H1], record(jobs, NOW)[H2])
        self.assertEqual(average(jobs, NOW)[H1], average(jobs, NOW)[H2])
        self.assertAlmostEqual(led.weights(NOW)[H1], round(0.5 * 4**0.8, 6), places=5)
        # a download pays its outcome times the size too, dated when it came
        led.signal("j1", {"kind": "download", "at_ms": NOW - 1})
        self.assertAlmostEqual(big.w, round(4**0.8, 6), places=5)
        self.assertAlmostEqual(changes_of(big)[-1]["d_weight"], round(0.5 * 4**0.8, 6), places=5)
        # a 1-2 star verdict is 0 whatever the size
        led.signal("j1", {"kind": "stars", "stars": 1, "at_ms": NOW})
        self.assertEqual(big.w, 0.0)

    def test_a_revision_no_counts_a_failure_and_an_improvement_are_size_1(self) -> None:
        led = self.ledger()
        rev = delivered("r", H1, NOW, size_counts=counts(40), revision=True)
        bare = delivered("b", H1, NOW)
        unknown = delivered("u", H1, NOW, size_counts={**counts(40), "version": 9})
        failed = JobOutcome(job="f", hotkey=H1, ended_ms=NOW, kind="gate", size_counts=counts(40))
        better = JobOutcome(
            job="i", hotkey=H1, ended_ms=NOW, kind="pass", lane="improvement",
            size_counts=counts(40),
        )  # fmt: skip
        for o in (rev, bare, unknown, failed, better):
            led.add(o)
        self.assertEqual((rev.size, rev.size_basis), (1.0, {"rule": "revision", "S": None}))
        self.assertEqual((bare.size, bare.size_basis), (1.0, {"rule": "none", "S": None}))
        self.assertEqual(unknown.size_basis["rule"], "none")
        self.assertEqual((failed.size, failed.w, better.size, better.w), (1.0, 0.0, 1.0, 0.25))

    def test_a_calibration_briefs_builds_share_their_median_as_it_moves(self) -> None:
        led = self.ledger()
        first = delivered("c1", H1, NOW - 3 * DAY, size_counts=counts(16), brief="set/7")
        led.add(first)
        self.assertEqual(first.size_basis, {"rule": "brief", "S": 16.0, "builds": 1})
        second = delivered("c2", H2, NOW - 2 * DAY, size_counts=counts(32), brief="set/7")
        led.add(second)
        self.assertEqual(first.size_basis, {"rule": "brief", "S": 24.0, "builds": 2})
        self.assertEqual(first.size, second.size)
        self.assertAlmostEqual(first.size, 3**0.8, places=6)
        third = delivered("c3", H1, NOW - DAY, size_counts=counts(8), brief="set/7")
        led.add(third)
        self.assertEqual({o.size_basis["S"] for o in (first, second, third)}, {16.0})
        self.assertAlmostEqual(first.w, round(0.5 * 2**0.8, 6), places=5)
        # another brief, a revision of this one and a build without counts are not in its median
        led.add(delivered("o", H1, NOW, size_counts=counts(100), brief="set/8"))
        led.add(delivered("rv", H1, NOW, size_counts=counts(100), brief="set/7", revision=True))
        led.add(delivered("nc", H1, NOW, brief="set/7"))
        self.assertEqual(first.size_basis, {"rule": "brief", "S": 16.0, "builds": 3})

    def test_the_report_publishes_the_size_and_recompute_rebuilds_it(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            led = Ledger(report_dir=Path(d))
            led.set_size_from(START)
            led.add(delivered("j1", H1, NOW - DAY, size_counts=counts(32)))
            led.add(delivered("c1", H2, NOW - DAY, size_counts=counts(16), brief="set/7"))
            led.add(delivered("c2", H1, NOW - DAY, size_counts=counts(32), brief="set/7"))
            rep = led.report(
                NOW, {H1: 1, H2: 2}, owner_hotkey="5" + "O" * 47, admitted=[H1, H2],
                reachable=[H1, H2],
            )  # fmt: skip
            self.assertEqual(rep["constants"]["size"], {**SIZE, "from_ms": START})
            rows = {r["job"]: r for r in rep["jobs"]}
            # never which jobs are calibration ones
            self.assertNotIn("brief", rows["c1"])
            self.assertNotIn("set/7", json.dumps(rep))
            self.assertEqual(rows["c1"]["size_basis"], {"rule": "measured", "S": 24.0})
            self.assertEqual(rows["j1"]["size_basis"], {"rule": "measured", "S": 32})
            self.assertEqual(rows["j1"]["size_counts"], counts(32))
            self.assertEqual(rows["j1"]["parts"]["size"], rows["j1"]["size"])
            got = recompute(json.loads(json.dumps(rep)))
            self.assertEqual((got["mismatches"], got["differences"]), ([], []))
            self.assertTrue(got["matches_published"])
            # a size that its S does not give is named
            bad = json.loads(json.dumps(rep))
            for r in bad["jobs"]:
                if r["job"] == "j1":
                    r["size"] = 4.0
            kinds = {m.get("points") for m in recompute(bad)["mismatches"]}
            self.assertIn("size", kinds)
            # a report from before the rule: every job is size 1
            old = json.loads(json.dumps(rep))
            del old["constants"]["size"]
            for r in old["jobs"]:
                for k in ("size", "size_counts", "size_basis", "revision"):
                    r.pop(k, None)
                r["w"] = 0.5
                r["parts"].pop("size", None)
            self.assertEqual(recompute(old)["mismatches"], [])

    def test_the_start_and_the_brief_are_kept_by_the_store(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            store = Store(Path(d) / "state.db")
            led = Ledger(store=store)
            led.set_size_from(START)
            led.add(delivered("c1", H1, NOW - DAY, size_counts=counts(16), brief="set/7"))
            again = Ledger(store=Store(Path(d) / "state.db"))
            self.assertEqual(again.size_from_ms, START)
            o = again.outcomes[0]
            self.assertEqual((o.brief, o.size_basis["rule"]), ("set/7", "brief"))
            again.add(delivered("c2", H2, NOW, size_counts=counts(32), brief="set/7"))
            self.assertEqual(o.size_basis["S"], 24.0)


class TestFlag(unittest.TestCase):
    def test_the_start_reads_a_utc_time_milliseconds_or_off(self) -> None:
        self.assertEqual(size_from_ms("off"), 0)
        self.assertEqual(size_from_ms("1796000000000"), 1796000000000)
        self.assertEqual(size_from_ms("2026-12-20T00:00Z"), 1797724800000)
        self.assertEqual(size_from_ms("2026-12-20T01:00:00+01:00"), 1797724800000)
        with self.assertRaises(ValueError):
            size_from_ms("soon")

    def test_the_flag_sets_and_saves_and_without_it_the_saved_value_stays(self) -> None:
        led = Ledger()
        self.assertEqual(apply_size_flag(led, None), "default")
        self.assertEqual(apply_size_flag(led, "2026-12-20T00:00Z"), "flag")
        self.assertEqual(led.size_from_ms, 1797724800000)
        self.assertEqual(apply_size_flag(led, None), "saved")
        with self.assertRaises(SystemExit):
            apply_size_flag(led, "soon")


class TestJobFacts(unittest.TestCase):
    def test_a_revision_changes_a_delivered_version(self) -> None:
        self.assertFalse(is_revision(Job(job="j", brief="b")))
        self.assertTrue(is_revision(Job(job="j", brief="b", seed="ws-delivered")))
        style = Job(job="j", brief="b", seed="ws", style={"baseline": {"contract": "c"}})
        self.assertTrue(is_revision(style))
        first = Job(job="j", brief="b", seed="ws-unfinished", continuation={"base": ""})
        self.assertFalse(is_revision(first))
        later = Job(job="j", brief="b", seed="ws-unfinished", continuation={"base": "ws-d"})
        self.assertTrue(is_revision(later))

    def test_a_calibration_brief_is_its_set_and_id(self) -> None:
        self.assertEqual(calibration_brief({"set": "s", "id": "7", "generator": "g"}), "s/7")
        self.assertEqual(calibration_brief({"set": "s", "id": 7}), "s/7")
        self.assertEqual(calibration_brief({"set": "s"}), "")
        self.assertEqual(calibration_brief({}), "")


class SizedPlatform(FakePlatform):
    """The validator's ``watt report`` answers Watt's size block in its run data, for the digest it
    built (``size``: 0 for an older Watt that answers none)."""

    size: Any = None
    size_digest: str | None = None
    """the digest the block names; None: the one the run built"""

    def digest(self, ws: str) -> str:
        """The design's digest, without ``.watt/`` and ``build/`` (a report may then name it)."""
        files = {
            k: v for k, v in self.ws[ws]["files"].items() if not k.startswith((".watt/", "build/"))
        }
        return str(abs(hash(json.dumps(files, sort_keys=True))))

    def run(self, ws: str, command: str, args: Any = None, **kw: Any) -> dict[str, Any]:
        out = super().run(ws, command, args, **kw)
        if command == "report" and out.get("ok") and self.size is not None:
            said = self.digest(ws) if self.size_digest is None else self.size_digest
            size = {**self.size, "digest": said}
            out = {**out, "data": {**(out.get("data") or {}), "size": size}}
        return out


class TestDeskSize(unittest.TestCase):
    def setUp(self) -> None:
        self.p = SizedPlatform()
        self.p.size = block(9, 4, 3)
        self.ledger = Ledger(hour_ms=HOUR_MS)
        self.ledger.set_size_from(1)
        self.reg = [A, B]
        self.desk = Desk(
            self.p,
            self.ledger,
            registered=lambda: self.reg,
            clock=Clock(),
            rng=random.Random(7),  # noqa: S311 -- a test's seed
        )
        for hk in self.reg:
            self.desk.agent_key(hk)
            self.desk.miners[hk].admitted = True

    def tearDown(self) -> None:
        self.desk.stop()

    def tick(self) -> None:
        self.desk.tick()
        self.assertTrue(self.desk.wait_idle())

    def poll(self, *hks: str) -> dict[str, dict[str, Any]]:
        return {hk: self.desk.work(hk) for hk in hks}

    def enqueue(self, body: dict[str, Any]) -> None:
        self.p.queue.append(dict(body))
        self.tick()

    def assigned(self) -> tuple[str, dict[str, Any]]:
        for hk, w in self.poll(*self.reg).items():
            if w["job"]:
                return hk, w
        raise AssertionError("nobody has the job")

    def deliver(self, job: str, **claim: Any) -> JobOutcome:
        self.poll(*self.reg)
        self.enqueue({"job": job, "brief": "A wall hook for my coat.", **claim})
        hk, w = self.assigned()
        self.desk.accept(hk, job)
        self.p.work(w["workspace"], GOOD, deliverable=True)
        # the miner's own report, at the very digest, says the device is far bigger: never read
        mine = {"digest": self.p.digest(w["workspace"]), "size": block(40, 30, 20)}
        self.p.ws[w["workspace"]]["files"]["build/report.json"] = json.dumps(mine)
        self.desk.submit(hk, job, w["workspace"], "d")
        st = wait_state(self.desk, job, ("done",))
        self.assertEqual(st["result"]["label"], "delivered")
        return next(o for o in self.ledger.outcomes if o.job == job)

    def test_the_size_comes_from_the_validators_own_gate_run(self) -> None:
        o = self.deliver("j1")
        self.assertEqual(
            o.size_counts, {"version": 1, "musts": 9, "parts": 4, "bought": 3, "S": 16}
        )
        self.assertEqual((o.revision, o.brief), (False, ""))
        self.assertAlmostEqual(o.size, 2**0.8, places=6)
        self.assertEqual(o.s, 0.5)

    def test_a_report_the_miner_left_counts_for_nothing(self) -> None:
        """No size in the gate run's answer (an older Watt): the miner's own report.json, with an
        inflated S at what may be the very digest, is never read."""
        self.p.size = None
        o = self.deliver("j1")
        self.assertEqual((o.size_counts, o.size, o.w), ({}, 1.0, 0.5))
        self.assertEqual(o.size_basis, {"rule": "none", "S": None})

    def test_a_block_of_another_digest_is_size_1(self) -> None:
        self.p.size_digest = "another"
        o = self.deliver("j1")
        self.assertEqual((o.size_counts, o.size), ({}, 1.0))

    def test_a_block_naming_no_digest_is_size_1(self) -> None:
        self.p.size_digest = ""
        o = self.deliver("j1")
        self.assertEqual((o.size_counts, o.size), ({}, 1.0))

    def test_an_invalid_block_in_the_run_is_size_1(self) -> None:
        self.p.size = block(9, 4, 3, s=60)
        o = self.deliver("j1")
        self.assertEqual((o.size_counts, o.size), ({}, 1.0))

    def test_a_calibration_job_names_its_brief(self) -> None:
        o = self.deliver("c1", calibration={"set": "s", "id": "3"})
        self.assertEqual((o.brief, o.size_basis["rule"]), ("s/3", "brief"))


if __name__ == "__main__":
    unittest.main()
